import asyncio
import logging
from collections import defaultdict
from collections.abc import Collection, Sequence
from typing import cast

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import get_user_by_id
from crud.binary_change.repairs import deletion_scope as binary_repair_deletion_scope
from crud.binary_change.requests import mark_deleted as retire_binary_requests
from crud.change import results as comparison_crud
from crud.exports import change_zip, pdf_reports
from crud.exports.records import invalidate_results
from crud.identification.requests import mark_deleted as retire_identification_requests
from crud.identification.results import lock_classification_staging
from crud.history import deletion as history_crud
from crud.personal_tasks.attempts import withdrawn_task_results
from models.binary_change_results import BinaryChangeResult
from models.change_results import ChangeResult
from models.classification_results import ClassificationResult
from models.personal_tasks import AttemptStatus
from schemas.exports.contracts import ExportSource
from schemas.exports.pdf import PdfSource
from schemas.history.contracts import HistoryDeletionKind
from services.binary_change.repair_artifacts import deletion_raster_signatures
from services.binary_change.repairs import stop_deleted_repairs
from services.image.errors import WorkflowConflictError
from services.personal_tasks.change_zip import record_zip_outcome
from services.personal_tasks.exports import record_export_outcome
from services.personal_tasks.pdf_reports import record_report_outcome
from services.resource import cleanup, recovery
from utils.security.jwt_utils import create_history_deletion_token, verify_history_deletion_token


logger = logging.getLogger(__name__)


async def _identification_references(db: AsyncSession, user_id: int, result_ids: Collection[str | int]):
    rows = await history_crud.list_identification_references(db, result_ids)
    references: dict[str | int, list[dict]] = defaultdict(list)
    for change_id, owner_id, before_id, after_id, staged_before_id, staged_after_id, before_name, after_name in rows:
        for result_id in {before_id, after_id, staged_before_id, staged_after_id}.intersection(result_ids):
            related = references[result_id]
            if owner_id == user_id:
                related.append({
                    "result_id": change_id,
                    "before_image_name": before_name,
                    "after_image_name": after_name,
                })
    return references


async def _select_candidates(
    db: AsyncSession, user_id: int, history: HistoryDeletionKind, result_ids: Sequence[str | int], *, lock: bool,
):
    model = ClassificationResult if history == "identification" else ChangeResult
    if history == "identification":
        primary_ids = result_ids
        binary_ids = []
    else:
        primary_ids = [result_id for result_id in result_ids if isinstance(result_id, int)]
        binary_ids = [result_id.removeprefix("binary:") for result_id in result_ids if isinstance(result_id, str)]

    owned: dict[str | int, ClassificationResult | ChangeResult | BinaryChangeResult] = {}
    if primary_ids:
        primary = await history_crud.list_owned_deletable_history(db, model, user_id, primary_ids, lock=lock)
        owned.update((cast(str | int, row.id), row) for row in primary)
    if binary_ids:
        binary = await history_crud.list_owned_succeeded_binary(db, user_id, binary_ids, lock=lock)
        owned.update((f"binary:{row.id}", row) for row in binary)
    references = await _identification_references(db, user_id, owned) if owned and history == "identification" else {}
    withdrawn: dict[str, AttemptStatus] = {}
    if owned and history == "identification":
        withdrawn = await withdrawn_task_results(db, user_id, "identification", [str(key) for key in owned])
    elif binary_ids:
        withdrawn = {f"binary:{result_id}": status for result_id, status in
                     (await withdrawn_task_results(db, user_id, "binary_change", binary_ids)).items()}

    candidates = []
    excluded: list[dict] = []
    for result_id in dict.fromkeys(result_ids):
        if result_id not in owned:
            excluded.append({"result_id": result_id, "reason": "NOT_AVAILABLE", "references": []})
        elif result_id in references:
            excluded.append({"result_id": result_id, "reason": "REFERENCED", "references": references[result_id]})
        elif isinstance(result_id, str) and result_id in withdrawn:
            reason = "CANCELLED_TASK" if withdrawn[result_id] == "CANCELLED" else "STOPPED_TASK"
            excluded.append({"result_id": result_id, "reason": reason, "references": []})
        else:
            candidates.append((result_id, owned[result_id]))
    return candidates, excluded


async def preview_history_deletion(
    db: AsyncSession, user_id: int, history: HistoryDeletionKind, result_ids: Sequence[str | int],
):
    candidates, excluded = await _select_candidates(db, user_id, history, result_ids, lock=False)
    deletable_ids = [result_id for result_id, _ in candidates]
    binary_ids = [row.id for _, row in candidates if isinstance(row, BinaryChangeResult)]
    comparison_ids = [row.id for _, row in candidates if isinstance(row, ChangeResult)]
    scope = {}
    affected_repairs = {}
    if binary_ids:
        active, published = await binary_repair_deletion_scope(db, user_id, binary_ids)
        rasters = await asyncio.to_thread(deletion_raster_signatures, binary_ids)
        scope = {"active_binary_repairs": active, "published_binary_repairs": published,
                 "binary_raster_signatures": rasters}
        affected_repairs = {"binary_repairs_to_stop": len(active),
                            "binary_rasters_to_delete": sum(signature != 0 for signature in rasters)}
    latest_report, products_to_delete, reports_to_stop = await pdf_reports.deletion_scope(
        db, user_id, comparison_ids, binary_ids,
    )
    affected_reports = {}
    if latest_report is not None:
        scope["latest_pdf_report_id"] = [latest_report]
        affected_reports = {
            "pdf_reports_to_delete": products_to_delete,
            "pdf_reports_to_stop": reports_to_stop,
        }
    latest_zip, ready_zips, zips_to_stop = await change_zip.deletion_scope(db, user_id, comparison_ids)
    affected_zips = {}
    if latest_zip is not None:
        scope["latest_change_zip_id"] = [latest_zip]
        scope["ready_change_zip_ids"] = sorted(ready_zips)
        affected_zips = {"change_zips_to_delete": len(ready_zips), "change_zips_to_stop": zips_to_stop}
    confirmation_token = create_history_deletion_token(user_id, history, deletable_ids, scope=scope) if deletable_ids else None
    return {"deletable_ids": deletable_ids, "excluded": excluded, "confirmation_token": confirmation_token,
            **affected_repairs, **affected_reports, **affected_zips}


async def confirm_history_deletion(
    db: AsyncSession, user_id: int, history: HistoryDeletionKind, token: str,
):
    result_ids, scope = verify_history_deletion_token(token, user_id, history)
    await get_user_by_id(db, user_id, lock=True)
    if history == "identification":
        await lock_classification_staging(db, user_id)
    candidates, skipped = await _select_candidates(db, user_id, history, result_ids, lock=True)
    if not candidates:
        return {"deleted_ids": [], "skipped": skipped}
    binary_result_ids = [row.id for _, row in candidates if isinstance(row, BinaryChangeResult)]
    if binary_result_ids:
        active, published = await binary_repair_deletion_scope(db, user_id, binary_result_ids)
        changed_rasters = False
        prior_rasters = scope.get("binary_raster_signatures")
        if prior_rasters is not None:
            previewed_ids = [result_id.removeprefix("binary:") for result_id in result_ids if isinstance(result_id, str)]
            previewed_rasters = dict(zip(previewed_ids, prior_rasters, strict=True))
            rasters = await asyncio.to_thread(deletion_raster_signatures, binary_result_ids)
            changed_rasters = any(
                signature != 0 and signature != previewed_rasters[result_id]
                for result_id, signature in zip(binary_result_ids, rasters, strict=True)
            )
        if (changed_rasters or set(active).difference(scope.get("active_binary_repairs", ()))
                or set(published).difference(scope.get("published_binary_repairs", ()))):
            raise WorkflowConflictError(
                "二值检测修复已改变删除范围。请重新查看可删除的记录和受影响的修复，再确认删除。",
                error_code="BINARY_REPAIR_DELETE_PREVIEW_CHANGED",
            )

    comparison_ids = tuple(cast(int, result_id) for result_id, row in candidates if isinstance(row, ChangeResult))
    latest_report, _, _ = await pdf_reports.deletion_scope(db, user_id, comparison_ids, binary_result_ids)
    if latest_report is not None and latest_report > scope.get("latest_pdf_report_id", [0])[0]:
        raise WorkflowConflictError(
            "已有新的 PDF 报告申请。请重新核对受影响的报告和任务，再确认删除。",
            error_code="PDF_REPORT_DELETE_PREVIEW_CHANGED",
        )
    latest_zip, ready_zips, _ = await change_zip.deletion_scope(db, user_id, comparison_ids)
    new_request = latest_zip is not None and latest_zip > scope.get("latest_change_zip_id", [0])[0]
    if new_request or set(ready_zips).difference(scope.get("ready_change_zip_ids", ())):
        raise WorkflowConflictError(
            "ZIP 打包任务或成品增加，请重新核对受影响的压缩包和任务，再确认删除。",
            error_code="CHANGE_ZIP_DELETE_PREVIEW_CHANGED",
        )
    failed_attempt_ids = await comparison_crud.related_failed_attempts(db, user_id, comparison_ids) if comparison_ids else ()
    identification_rows = [row for _, row in candidates if isinstance(row, ClassificationResult)]
    identification_tasks = set()
    failed_identifications: list[ClassificationResult] = []
    if identification_rows:
        identification_tasks = await history_crud.tasks_ending_at(db, user_id, "identification", [row.id for row in identification_rows])
    if identification_tasks:
        previous = await history_crud.exclusive_failed_identification_results(db, user_id, identification_tasks)
        if previous:
            protected = await comparison_crud.list_classification_sources_in_use(
                db, user_id, {row.id for row in previous}, excluding=(),
            )
            failed_identifications = [row for row in previous if row.id not in protected]
    identification = [(row.id, row.classes_path, row.valid_mask_path) for row in (*identification_rows, *failed_identifications)]
    binary_tasks = await history_crud.tasks_ending_at(
        db, user_id, "binary_change", binary_result_ids,
    ) if binary_result_ids else set()
    failed_binary = await history_crud.exclusive_failed_binary_results(db, user_id, binary_tasks) if binary_tasks else ()
    binary_ids = [*binary_result_ids, *(row.id for row in failed_binary)]
    operation_id = await cleanup.prepare_history_cleanup(
        db, user_id,
        identification_artifacts=identification,
        comparison_result_ids=(*comparison_ids, *failed_attempt_ids),
        binary_result_ids=tuple(binary_ids),
    )
    deleted_ids = [result_id for result_id, _ in candidates]
    export_sources: tuple[tuple[ExportSource, Sequence[str | int]], ...] = (
        ("identification", [row.id for row in identification_rows]),
        ("classification_change", comparison_ids),
        ("binary_change", binary_result_ids),
    )
    try:
        for source, ids in export_sources:
            for export in await invalidate_results(db, user_id, source, ids):
                await record_export_outcome(db, export, export.updated_at)
        pdf_sources: tuple[tuple[PdfSource, Sequence[str | int]], ...] = (
            ("classification_change", comparison_ids), ("binary_change", binary_result_ids),
        )
        for pdf_source, ids in pdf_sources:
            for pdf in await pdf_reports.invalidate_results(db, user_id, pdf_source, ids):
                await record_report_outcome(db, pdf, pdf.updated_at)
        for zip_export in await change_zip.invalidate_results(db, user_id, comparison_ids):
            await record_zip_outcome(db, zip_export, zip_export.updated_at)
        if identification:
            identification_ids = [result_id for result_id, _, _ in identification]
            await history_crud.keep_shared_identification_jobs(db, user_id, identification_ids)
            await retire_identification_requests(db, user_id, result_ids=identification_ids, task_ids=identification_tasks)
        if identification_tasks:
            await history_crud.delete_owned_tasks(db, user_id, "identification", identification_tasks)
        if binary_ids:
            await stop_deleted_repairs(db, user_id, binary_ids)
            await retire_binary_requests(db, user_id, result_ids=binary_ids, task_ids=binary_tasks)
        if binary_tasks:
            await history_crud.delete_owned_tasks(db, user_id, "binary_change", binary_tasks)
        if comparison_ids:
            await comparison_crud.mark_submissions_deleted(db, user_id, (*comparison_ids, *failed_attempt_ids))
        if failed_attempt_ids:
            await comparison_crud.delete_removable_attempts(db, user_id, failed_attempt_ids)
        await history_crud.delete_results(db, (*(row for _, row in candidates), *failed_identifications, *failed_binary))
    except Exception:
        await db.rollback()
        try:
            cleanup.cancel_cleanup(operation_id)
        except OSError:
            logger.exception("撤销历史清理记录失败 operation_id=%s", operation_id)
        raise

    try:
        await db.commit()
    except DBAPIError:
        # A database error does not establish whether COMMIT succeeded.
        try:
            await db.rollback()
            await recovery.recover_operation(db, operation_id)
        except Exception:
            logger.exception("历史删除提交结果待恢复 operation_id=%s", operation_id)
        raise
    try:
        await recovery.recover_operation(db, operation_id)
    except Exception:
        logger.exception("历史记录已删除，专属文件清理待恢复 operation_id=%s", operation_id)
    return {"deleted_ids": deleted_ids, "skipped": skipped}
