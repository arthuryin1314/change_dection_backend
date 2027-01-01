import json
import logging
from collections import defaultdict
from collections.abc import Collection, Sequence
from dataclasses import dataclass
from hashlib import sha256
from typing import cast

from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import get_user_by_id
from crud.binary_change.requests import mark_deleted as retire_binary_requests
from crud.change import results as comparison_crud
from crud.identification.requests import mark_deleted as retire_identification_requests
from crud.identification.results import lock_classification_staging
from crud.history import deletion as history_crud
from crud.personal_tasks.attempts import withdrawn_task_results
from models.binary_change_results import BinaryChangeResult
from models.change_results import ChangeResult
from models.classification_results import ClassificationResult
from models.personal_tasks import AttemptStatus
from schemas.exports.contracts import ExportSource
from schemas.history.contracts import HistoryDeletionKind
from services.binary_change.repairs import stop_deleted_repairs
from services.change.mapping_execution import settle_deleted_mapping, signal_mapping_stop
from services.exports.history_cleanup import retire_exports
from services.exports.legacy_pdf import affected_generations
from services.history.deletion_impact import HistoryResult, collect_impacts, impact_counts
from services.image.errors import WorkflowConflictError
from services.resource import cleanup, recovery
from utils.security.jwt_utils import create_history_deletion_token, verify_history_deletion_token


logger = logging.getLogger(__name__)


class HistorySessionExpired(Exception):
    pass


@dataclass
class RelatedHistory:
    identification_tasks: set[int]
    binary_tasks: set[int]
    failed_identifications: Sequence[ClassificationResult]
    failed_comparisons: Sequence[int]
    failed_binary: Sequence[BinaryChangeResult]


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


async def _related_history(
    db: AsyncSession, user_id: int, candidates: Sequence[tuple[str | int, HistoryResult]], *, lock: bool,
) -> RelatedHistory:
    identification_ids = [row.id for _, row in candidates if isinstance(row, ClassificationResult)]
    comparison_ids = [row.id for _, row in candidates if isinstance(row, ChangeResult)]
    binary_ids = [row.id for _, row in candidates if isinstance(row, BinaryChangeResult)]
    identification_tasks = (
        await history_crud.tasks_ending_at(db, user_id, "identification", identification_ids) if identification_ids else set()
    )
    binary_tasks = await history_crud.tasks_ending_at(db, user_id, "binary_change", binary_ids) if binary_ids else set()
    failed_identifications: list[ClassificationResult] = []
    if identification_tasks:
        previous = await history_crud.exclusive_failed_identification_results(db, user_id, identification_tasks, lock=lock)
        if previous:
            protected = await comparison_crud.list_classification_sources_in_use(db, user_id, {row.id for row in previous})
            failed_identifications = [row for row in previous if row.id not in protected]
    failed_comparisons = await comparison_crud.related_failed_attempts(db, user_id, comparison_ids) if comparison_ids else ()
    failed_binary = await history_crud.exclusive_failed_binary_results(db, user_id, binary_tasks, lock=lock) if binary_tasks else ()
    return RelatedHistory(identification_tasks, binary_tasks, failed_identifications, failed_comparisons, failed_binary)


async def preview_history_deletion(
    db: AsyncSession, user_id: int, history: HistoryDeletionKind, result_ids: Sequence[str | int],
):
    candidates, excluded = await _select_candidates(db, user_id, history, result_ids, lock=False)
    return (await _deletion_preview(db, user_id, history, result_ids, candidates, excluded, lock=False))[0]


async def _deletion_preview(
    db: AsyncSession, user_id: int, history: HistoryDeletionKind, result_ids: Sequence[str | int],
    candidates: Sequence[tuple[str | int, HistoryResult]], excluded: list[dict], *, lock: bool,
) -> tuple[dict, str, RelatedHistory]:
    deletable_ids = [result_id for result_id, _ in candidates]
    related = await _related_history(db, user_id, candidates, lock=lock)
    removed_identification_ids = {row.id for _, row in candidates if isinstance(row, ClassificationResult)}
    removed_identification_ids.update(row.id for row in related.failed_identifications)
    impacts, identities = await collect_impacts(
        db, user_id, candidates, removed_identification_ids=removed_identification_ids, lock=lock,
    )
    # Workers may advance progress without changing which work or files the user confirmed.
    affected = [{key: value for key, value in item.items() if key != "status"} for item in impacts]
    scope_payload = (
        deletable_ids, excluded, affected, identities, sorted(related.identification_tasks), sorted(related.binary_tasks),
        sorted(removed_identification_ids), list(related.failed_comparisons), [row.id for row in related.failed_binary],
    )
    scope = sha256(json.dumps(scope_payload, sort_keys=True).encode()).hexdigest()
    token = create_history_deletion_token(user_id, history, list(dict.fromkeys(result_ids)), scope=scope) if candidates else None
    counts = impact_counts(impacts) if candidates else {}
    return {"deletable_ids": deletable_ids, "excluded": excluded, "impacts": impacts,
            "confirmation_token": token, **counts}, scope, related


async def confirm_history_deletion(
    db: AsyncSession, user_id: int, history: HistoryDeletionKind, token: str, *, token_version: int,
):
    result_ids, scope = verify_history_deletion_token(token, user_id, history)
    user = await get_user_by_id(db, user_id, lock=True, refresh=True)
    if user is None or user.token_version != token_version:
        raise HistorySessionExpired("登录凭证已失效，请重新登录。")
    if history == "identification":
        await lock_classification_staging(db, user_id)
    candidates, excluded = await _select_candidates(db, user_id, history, result_ids, lock=True)
    preview, current_scope, related = await _deletion_preview(db, user_id, history, result_ids, candidates, excluded, lock=True)
    if scope != current_scope:
        raise WorkflowConflictError(
            "删除影响已变化，请重新核对可删除的记录及相关成果和任务，再确认。",
            error_code="HISTORY_DELETE_PREVIEW_CHANGED", preview=preview,
        )
    if not candidates:
        return {"deleted_ids": [], "skipped": []}
    binary_result_ids = [row.id for _, row in candidates if isinstance(row, BinaryChangeResult)]
    comparison_ids = tuple(cast(int, result_id) for result_id, row in candidates if isinstance(row, ChangeResult))
    failed_attempt_ids = related.failed_comparisons
    identification_rows = [row for _, row in candidates if isinstance(row, ClassificationResult)]
    identification_tasks = related.identification_tasks
    failed_identifications = related.failed_identifications
    identification = [(row.id, row.classes_path, row.valid_mask_path) for row in (*identification_rows, *failed_identifications)]
    binary_tasks = related.binary_tasks
    failed_binary = related.failed_binary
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
    mappings_to_stop: list[tuple[int, str]] = []
    try:
        await retire_exports(db, user_id, export_sources, comparison_ids, binary_result_ids)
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
            for _, row in candidates:
                if isinstance(row, ChangeResult) and await settle_deleted_mapping(db, row):
                    mappings_to_stop.append((row.id, row.lease_owner))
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
    for generation in affected_generations(user_id, comparison_ids, binary_result_ids):
        generation.stop.set()
    for result_id, owner in mappings_to_stop:
        signal_mapping_stop(result_id, owner)
    try:
        await recovery.recover_operation(db, operation_id)
    except Exception:
        logger.exception("历史记录已删除，专属文件清理待恢复 operation_id=%s", operation_id)
    return {"deleted_ids": deleted_ids, "skipped": []}
