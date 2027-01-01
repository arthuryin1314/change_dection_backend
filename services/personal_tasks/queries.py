import asyncio
from datetime import datetime
from pathlib import Path
from typing import cast

from sqlalchemy.ext.asyncio import AsyncSession

from crud.binary_change.requests import request_for_attempt as binary_request_for_attempt
from crud.binary_change.tasks import latest_success_for_task
from crud.change.results import STALE_AFTER, get_history_by_id
from crud.exports import change_zip, pdf_reports, records as vector_exports
from crud.inference.jobs import ClassificationProgress
from crud.identification.requests import request_for_attempt
from crud.personal_tasks import queries
from crud.personal_tasks.queries import TaskSnapshot
from models.change_results import ChangeResult, has_saved_matrix
from models.classification_results import ClassificationResult
from models.inference_jobs import InferenceJob
from models.personal_tasks import TASK_TITLES
from schemas.change.contracts import ComparisonModelVersion
from schemas.change.errors import IDENTIFICATION_EXECUTION_FAILED, INPUT_VERSION_UNAVAILABLE
from schemas.inference.progress import InferenceWaitReason
from schemas.model.contracts import ModelType
from schemas.notifications.contracts import NotificationIdentificationTarget, NotificationTarget, NotificationTaskTarget
from schemas.personal_tasks.contracts import (
    AttemptStatus, TaskAttempt, TaskDetail, TaskItem, TaskKind, TaskList, TaskPeriodProgress, TaskPeriods, TaskStatusFilter,
    TaskTarget,
)
from services.binary_change.tasks import binary_task_options
from services.change.cancellation import comparison_can_cancel, comparison_can_stop
from services.change.inputs import comparison_input_unavailable
from services.change.mapping import mapping_actions, mapping_details
from services.change.recovery import is_checking
from services.identification.retry_options import CLEANUP_PENDING, failed_identification_options
from services.change.results import apply_period_source, live_period_status, public_period_failure, retry_unavailable_reason
from services.exports import change_zip_requests
from services.exports.presentation import to_item as export_item
from services.exports.requests import detail_from_record as export_detail
from services.exports.pdf_requests import detail_from_record as report_detail, to_item as report_item
from services.inference.errors import FAILURE_MESSAGES, identification_failure_detail, inference_failure_message
from services.inference.progress import wait_reason
from services.model.availability import assess_version, inspect_version
from services.model.storage import get_model_asset_store
from services.model.task_versions import public_model_snapshot, task_model_versions
from services.personal_tasks.exports import export_title
from services.personal_tasks.change_zip import zip_title
from services.personal_tasks.pdf_reports import report_title
from services.personal_tasks.attempts import stop_progress


_FAILED = ("FAILED", "TIMEOUT")
_ORIGINAL_UNAVAILABLE = "原影像文件已不可用，无法重试"
_CHANGE_FAILURES = {
    IDENTIFICATION_EXECUTION_FAILED: "其中一期地物识别失败，无法继续对比，请查看两期分类进度",
    INPUT_VERSION_UNAVAILABLE: "提交任务时使用的数据版本已不可用，请重新选择影像和模型",
    "CHANGE_RESULT_INTERRUPTED": "分类对比中断，请回到原任务核对",
    "GRID_MISMATCH": "两期影像的空间网格不匹配，无法完成分类对比",
    "NO_COMMON_VALID_AREA": "两期影像没有共同有效区域，无法完成分类对比",
    "AREA_GRID_UNSUPPORTED": "两期影像的坐标或分辨率无法用于分类对比",
    "INVALID_CHANGE_AREA": "两期分类的面积数据核验失败，无法完成分类对比",
    "SPATIAL_METADATA_UNAVAILABLE": "原影像的空间信息不可用，无法完成分类对比",
    "CHANGE_RESULT_FAILED": "分类对比失败，请联系开发人员",
}


def _period(
    snapshot: TaskSnapshot, period: str, record: ClassificationResult | None, job: InferenceJob | None,
    position: int | None,
) -> TaskPeriodProgress:
    row = snapshot.change
    assert row is not None
    live = None
    if row.status == "PROCESSING" and record is not None:
        live = ClassificationProgress(
            record.status, job.status if job is not None else None, job.execution_stage if job is not None else None,
            job.failure["code"] if job is not None and job.failure is not None else None, job=job,
        )
    data = live_period_status(row, period, live)
    if row.status == "FAILED":
        errors = row.error_data or {}
        stored = errors.get("period_progress", {}).get(period)
        if stored is not None:
            data = dict(stored)
            if "failure" in data:
                data["failure"] = public_period_failure(data["failure"]["code"])
        elif period in errors.get("periods", {}):
            code = errors["periods"][period].get("reason", "").partition(": ")[0]
            data.update(task_status="TIMEOUT" if code == "TIMEOUT" else "FAILED",
                        failure=public_period_failure(code if code in FAILURE_MESSAGES else IDENTIFICATION_EXECUTION_FAILED))
    if live is not None and job is not None:
        data.update(queue_position=position, wait_reason=wait_reason(job.status, job.execution_stage, snapshot.availability))
        if job.execution_stage == "RECOVERING" and job.last_execution_stage is not None:
            data["execution_stage"] = job.last_execution_stage
    apply_period_source(row, snapshot.binding, period, data)
    return TaskPeriodProgress.model_validate(data)


def _target(snapshot: TaskSnapshot) -> TaskTarget | None:
    identification, binary, change = snapshot.identification, snapshot.binary, snapshot.change
    if identification is not None:
        source = identification.source_snapshot or {}
        model = source.get("model", {})
        status = (assess_version(snapshot.model, snapshot.version, "land-cover", exact=True).status
                  if "version_id" in model else "LEGACY_UNVERIFIED")
        selection = snapshot.identification_selection or {"image_content_version": source.get("image_content_version")}
        return TaskTarget(
            kind="identification", id=identification.id, result_id=identification.id,
            request_id=str(snapshot.identification_request_id) if snapshot.identification_request_id is not None else None,
            image_id=cast(int | None, identification.source_image_id),
            model_id=model["id"] if "version_id" in model else None, model_name=model.get("name"),
            model_version=model.get("version"), model=ComparisonModelVersion.model_validate(public_model_snapshot(model, status)),
            **selection,
        )
    if binary is not None and snapshot.job is not None:
        model_status = assess_version(snapshot.model, snapshot.version, "change-detection", exact=True).status
        if snapshot.repair is not None:
            return TaskTarget(
                kind="binary_repair", id=binary.id, result_id=binary.id, history_available=True,
                request_id=str(snapshot.repair.primary_request_id), model_id=binary.model["id"],
                model_name=binary.model.get("name"), model_version=binary.model.get("version"),
                threshold=binary.model.get("threshold"),
            )
        succeeded = binary.succeeded_at is not None and snapshot.status not in ("CANCELLED", "STOPPING", "STOPPED")
        return TaskTarget(
            kind="binary_change", id=binary.id, result_id=binary.id if succeeded else None,
            before_image_id=binary.inputs[0]["id"],
            after_image_id=binary.inputs[1]["id"], model_id=binary.model["id"],
            before_sha256=binary.inputs[0].get("sha256"), after_sha256=binary.inputs[1].get("sha256"),
            model_name=binary.model.get("name"), model_version=binary.model.get("version"),
            before_image_content_version=binary.inputs[0].get("content_version"),
            after_image_content_version=binary.inputs[1].get("content_version"),
            threshold=binary.model.get("threshold"), history_succeeded=succeeded,
            model=ComparisonModelVersion.model_validate(public_model_snapshot(binary.model, model_status)),
        )
    if change is not None:
        model = change.submitted_inputs.get("model", {})
        status = (assess_version(snapshot.model, snapshot.version, "land-cover", exact=True).status
                  if "version_id" in model else "LEGACY_UNVERIFIED")
        selection = change.submitted_inputs.get("content_versions", {})
        if snapshot.binding is not None and snapshot.binding.selection is not None:
            selection = snapshot.binding.selection
        return TaskTarget(
            kind="classification_change", id=change.request_id, result_id=str(change.id),
            history_available=change.status == "SUCCEEDED" or has_saved_matrix(change),
            **mapping_actions(change),
            before_image_id=cast(int | None, change.before_image_id), after_image_id=cast(int | None, change.after_image_id),
            model_id=model["id"] if "version_id" in model else None, model_name=model.get("name"), model_version=model.get("version"),
            model=ComparisonModelVersion.model_validate(public_model_snapshot(model, status)), **selection,
            before_sha256=cast(str, snapshot.before.image_content_sha256) if snapshot.before is not None else None,
            after_sha256=cast(str, snapshot.after.image_content_sha256) if snapshot.after is not None else None,
        )
    return None


def _title(snapshot: TaskSnapshot) -> str:
    identification, binary, change = snapshot.identification, snapshot.binary, snapshot.change
    before, after = snapshot.image_name, snapshot.after_name
    if identification is not None and identification.source_snapshot is not None:
        before = identification.source_snapshot.get("image", {}).get("name") or before
    if binary is not None:
        before = binary.inputs[0].get("name") or before
        after = binary.inputs[1].get("name") or after
    if change is not None:
        metadata = change.submitted_inputs.get("snapshot_metadata", {})
        before = metadata.get("before", {}).get("name") or before
        after = metadata.get("after", {}).get("name") or after
    if before and after:
        return f"{before} → {after}"
    return before or after or f"{TASK_TITLES[snapshot.task.kind]} #{snapshot.task.id}"


def _failure_reason(kind: TaskKind, failure: dict | None, status: str) -> str | None:
    if status not in _FAILED:
        return None
    code = failure.get("code") if failure is not None else None
    if kind == "binary_repair" and code is not None:
        return inference_failure_message(code, binary=True, binary_repair=True)
    if kind == "classification_change":
        summary = _CHANGE_FAILURES.get(code or "", "分类对比失败，暂时无法确认具体原因")
        periods = failure.get("periods", {}) if failure is not None else {}
        details = [f"{label}：{inference_failure_message(periods[period]['code'], binary=False)}"
                   for period, label in (("before", "前期"), ("after", "后期")) if period in periods]
        return "。".join((summary, *details))
    if code is not None:
        return identification_failure_detail(code) if kind == "identification" else inference_failure_message(code, binary=True)
    return "任务失败，暂时无法确认具体原因"


def _current_failure(snapshot: TaskSnapshot) -> str | None:
    if snapshot.status == "PARTIAL":
        return (snapshot.change.mapping_message if snapshot.change is not None else None
                ) or "统计表已保存，变化图尚未完成。请在历史记录中查看统计表。"
    if snapshot.status != "FAILED":
        return None
    kind = snapshot.task.kind
    if snapshot.attempt.failure is not None:
        return _failure_reason(kind, snapshot.attempt.failure, snapshot.attempt.status)
    if snapshot.change is not None:
        row = snapshot.change
        if row.error_http_status is not None and row.error_http_status < 500 and row.error_code in _CHANGE_FAILURES:
            return row.error_message
        return _failure_reason(kind, {"code": row.error_code}, "FAILED")
    if snapshot.job is not None and snapshot.job.failure is not None:
        return _failure_reason(kind, snapshot.job.failure, snapshot.job.status)
    if snapshot.identification is not None and snapshot.identification.failure_detail is not None:
        return identification_failure_detail(snapshot.identification.failure_detail)
    return _failure_reason(kind, None, "FAILED")


def _model_type(kind: TaskKind) -> ModelType:
    return "change-detection" if kind == "binary_change" else "land-cover"


def _retry_unavailable(snapshot: TaskSnapshot) -> str | None:
    if snapshot.status != "FAILED":
        return None
    if snapshot.task.kind == "binary_repair":
        return "请打开原二值检测历史，重新核对成果后再决定是否修复"
    if not snapshot.image_path or (snapshot.task.kind != "identification" and not snapshot.after_path):
        return _ORIGINAL_UNAVAILABLE
    decision = assess_version(snapshot.model, snapshot.version, _model_type(snapshot.task.kind), exact=True)
    rejection = decision.rejection_for("retry_original")
    if rejection is not None:
        return rejection.message
    if snapshot.change is not None and (snapshot.change.error_data or {}).get("retryable") is False:
        return "原任务已无法继续，请返回业务页面核对影像和模型"
    if snapshot.identification is not None and snapshot.job is not None and not snapshot.job.can_retry:
        return CLEANUP_PENDING
    return None


def _originals_available(paths: tuple[str, ...]) -> bool:
    try:
        return all(Path(path).is_file() for path in paths)
    except OSError:
        return False


def _item(snapshot: TaskSnapshot) -> TaskItem:
    status = snapshot.status
    if snapshot.export is not None:
        item = export_item(snapshot.export, snapshot.observed_at)
        return TaskItem(
            id=snapshot.task.id, kind="vector_export", status=status, title=export_title(snapshot.export),
            created_at=snapshot.task.created_at, updated_at=snapshot.export.updated_at,
            revision=int(snapshot.observed_at.timestamp()) * 1_000_000 + snapshot.observed_at.microsecond,
            current_attempt_no=snapshot.attempt.attempt_no, phase=item.status.upper(), periods=None,
            queue_position=None, wait_reason=None, target=None, export_item=item,
            failure_reason=(snapshot.attempt.failure or {}).get("message"), retry_unavailable_reason=None,
            legacy_unverified=snapshot.task.legacy_unverified,
        )
    if snapshot.pdf_report is not None:
        report = report_item(snapshot.pdf_report, snapshot.observed_at)
        return TaskItem(
            id=snapshot.task.id, kind="pdf_report", status=status, title=report_title(snapshot.pdf_report),
            created_at=snapshot.task.created_at, updated_at=snapshot.pdf_report.updated_at,
            revision=int(snapshot.observed_at.timestamp()) * 1_000_000 + snapshot.observed_at.microsecond,
            current_attempt_no=snapshot.attempt.attempt_no, phase=report.phase, periods=None,
            queue_position=None, wait_reason=None,
            target=TaskTarget(kind="pdf_report", id=str(report.id), result_id=report.result_id),
            report_item=report, failure_reason=(snapshot.attempt.failure or {}).get("message"),
            retry_unavailable_reason=None, legacy_unverified=snapshot.task.legacy_unverified,
        )
    if snapshot.change_zip is not None:
        zip_item = change_zip_requests.to_item(snapshot.change_zip, snapshot.observed_at)
        return TaskItem(
            id=snapshot.task.id, kind="change_zip", status=status, title=zip_title(snapshot.change_zip),
            created_at=snapshot.task.created_at, updated_at=snapshot.change_zip.updated_at,
            revision=int(snapshot.observed_at.timestamp()) * 1_000_000 + snapshot.observed_at.microsecond,
            current_attempt_no=snapshot.attempt.attempt_no, phase=zip_item.status.upper(), periods=None,
            queue_position=None, wait_reason=None,
            target=TaskTarget(kind="change_zip", id=str(zip_item.id), result_id=zip_item.result_id),
            zip_item=zip_item, failure_reason=(snapshot.attempt.failure or {}).get("message"),
            retry_unavailable_reason=None, legacy_unverified=snapshot.task.legacy_unverified,
        )
    change, job = snapshot.change, snapshot.job
    phase: str = status
    reason: InferenceWaitReason | None = None
    periods = None
    can_cancel = False
    can_stop = False
    position = snapshot.position if status == "QUEUED" else None
    if status in ("QUEUED", "RUNNING"):
        if change is not None:
            phase = cast(str, change.phase)
            if is_checking(change, stale=change.heartbeat_at <= snapshot.observed_at - STALE_AFTER):
                reason = "VERIFYING"
        elif job is not None:
            phase = job.execution_stage or job.status
            if job.execution_stage == "RECOVERING" and job.last_execution_stage is not None:
                phase = job.last_execution_stage
            reason = wait_reason(job.status, job.execution_stage, snapshot.availability)
        else:
            reason = "VERIFYING"
    elif status == "FAILED":
        if change is not None:
            phase = (change.error_data or {}).get("last_phase", phase)
        elif job is not None and job.last_execution_stage is not None:
            phase = job.last_execution_stage
    if change is not None:
        periods = TaskPeriods(
            before=_period(snapshot, "before", snapshot.before, snapshot.before_job, snapshot.before_position),
            after=_period(snapshot, "after", snapshot.after, snapshot.after_job, snapshot.after_position),
        )
        can_cancel = comparison_can_cancel(
            change,
            snapshot.before_job if periods.before.status == "PENDING" else None,
            snapshot.after_job if periods.after.status == "PENDING" else None,
        )
        can_stop = comparison_can_stop(change, can_cancel=can_cancel)
        if status == "RUNNING" and phase in ("PREPARING", "WAITING_BEFORE", "ENSURING_BEFORE", "ENSURING_AFTER"):
            running_periods = [p for p in (periods.before, periods.after) if p.task_status == "RUNNING"]
            queued_periods = [p for p in (periods.before, periods.after) if p.task_status == "QUEUED"]
            current_periods = running_periods or queued_periods
            if queued_periods and not running_periods:
                status = "QUEUED"
                position = min((p.queue_position for p in queued_periods if p.queue_position is not None), default=None)
            reason = reason or next((p.wait_reason for p in current_periods if p.wait_reason is not None), None)
    elif status == "QUEUED" and job is not None and job.can_cancel_queued:
        can_cancel = (snapshot.identification is not None and snapshot.identification.status == "PROCESSING"
                      or snapshot.binary is not None and snapshot.binary.succeeded_at is None)
    elif job is not None and job.can_request_stop:
        can_stop = (snapshot.identification is not None and snapshot.identification.status == "PROCESSING"
                    or snapshot.binary is not None and snapshot.binary.succeeded_at is None)

    updated_at = snapshot.attempt.finished_at
    if change is not None and has_saved_matrix(change) and updated_at is not None:
        updated_at = max(updated_at, change.heartbeat_at)
    if updated_at is None:
        times = [snapshot.attempt.started_at]
        if snapshot.attempt.stop_requested_at is not None:
            times.append(snapshot.attempt.stop_requested_at)
        results: tuple[ClassificationResult | ChangeResult | None, ...] = (snapshot.identification, snapshot.change)
        if change is not None and change.status == "PROCESSING":
            results += (snapshot.before, snapshot.after)
        for result in results:
            if result is not None:
                times.append(cast(datetime, result.heartbeat_at))
        for observed_job in (job, snapshot.before_job, snapshot.after_job):
            if observed_job is not None:
                times.append(observed_job.progress_updated_at)
        updated_at = max(times)

    kind = snapshot.task.kind
    return TaskItem(
        id=snapshot.task.id, kind=kind, status=status, title=_title(snapshot), created_at=snapshot.task.created_at,
        can_cancel=can_cancel and snapshot.attempt.status == "PROCESSING" and not snapshot.task.legacy_unverified,
        **stop_progress(snapshot.attempt, can_stop=(
            can_stop and snapshot.attempt.status == "PROCESSING" and not snapshot.task.legacy_unverified
        )).model_dump(),
        updated_at=updated_at, revision=int(snapshot.observed_at.timestamp()) * 1_000_000 + snapshot.observed_at.microsecond,
        current_attempt_no=snapshot.attempt.attempt_no,
        phase=phase,
        periods=periods, queue_position=position, wait_reason=reason, target=_target(snapshot),
        failure_reason=_current_failure(snapshot), retry_unavailable_reason=_retry_unavailable(snapshot),
        legacy_unverified=snapshot.task.legacy_unverified,
    )


async def get_page(
    db: AsyncSession, user_id: int, *, page: int, limit: int, kind: TaskKind | None, status: TaskStatusFilter | None,
) -> TaskList:
    snapshots, total, active_count = await queries.snapshots(
        db, user_id, offset=(page - 1) * limit, limit=limit, kind=kind, status=status,
    )
    return TaskList(items=[_item(snapshot) for snapshot in snapshots], total=total, active_count=active_count)


async def get_detail(db: AsyncSession, user_id: int, task_id: int) -> TaskDetail | None:
    snapshots, _, _ = await queries.snapshots(db, user_id, task_id=task_id)
    if not snapshots:
        return None
    snapshot = snapshots[0]
    item = _item(snapshot)
    if snapshot.change is not None and item.target is not None and item.target.history_available:
        mapping = await mapping_details(snapshot.change)
        item.target = TaskTarget.model_validate({**item.target.model_dump(), **mapping})
    if snapshot.export is not None:
        item.export_item = await export_detail(db, snapshot.export, snapshot.observed_at)
        item.phase = item.export_item.status.upper()
    if snapshot.pdf_report is not None:
        item.report_item = await report_detail(db, snapshot.pdf_report, snapshot.observed_at)
        item.phase = item.report_item.phase
    if snapshot.change_zip is not None:
        item.zip_item = await change_zip_requests.task_item(db, snapshot.change_zip, snapshot.observed_at)
        item.phase = item.zip_item.status.upper()
    assert snapshot.attempts is not None
    attempts = []
    for attempt in snapshot.attempts:
        current = attempt["number"] == snapshot.attempt.attempt_no
        status: AttemptStatus = attempt["status"]
        finished_at = attempt["finished_at"]
        if current and status == "PROCESSING" and item.status in ("SUCCEEDED", "FAILED"):
            # Recovery can finish pre-migration work that had no tracked inference job.
            status = "TIMEOUT" if snapshot.job is not None and snapshot.job.status == "TIMEOUT" else item.status
            finished_at = item.updated_at
        attempts.append(TaskAttempt(
            number=attempt["number"], status="PARTIAL" if current and item.status == "PARTIAL" else status,
            started_at=attempt["started_at"], finished_at=finished_at,
            failure_reason=item.failure_reason if current else _failure_reason(item.kind, attempt["failure"], status),
        ))
    if snapshot.binary is not None and snapshot.repair is None and item.target is not None:
        if len(attempts) > 1 and item.target.result_id is None:
            item.target.result_id = await latest_success_for_task(db, user_id, task_id)
            item.target.history_succeeded = item.target.result_id is not None
        receipt = await binary_request_for_attempt(db, user_id, task_id, item.current_attempt_no)
        if receipt is not None:
            item.target.request_id = str(receipt.request_id)
            selection = receipt.selection or {}
            item.target.selected_model_version_id = selection.get("selected_version_id")
            item.target.selected_model_version = selection.get("selected_version")
    if item.status == "FAILED" and snapshot.change is not None and item.target is not None:
        original, current, decision = await task_model_versions(db, snapshot.change.submitted_inputs.get("model", {}), "land-cover")
        item.target.model = ComparisonModelVersion.model_validate(original)
        item.target.current_model = ComparisonModelVersion.model_validate(current) if current is not None else None
        unavailable = retry_unavailable_reason(snapshot.change, decision)
        paths = tuple(path for path in (snapshot.image_path, snapshot.after_path) if path)
        if len(paths) != 2 or not await asyncio.to_thread(_originals_available, paths):
            item.input_unavailable_reason = _ORIGINAL_UNAVAILABLE
        else:
            item.input_unavailable_reason = await comparison_input_unavailable(db, user_id, snapshot.change.submitted_inputs)
        item.retry_unavailable_reason = item.input_unavailable_reason or unavailable
    elif item.status == "FAILED" and snapshot.identification is not None and item.target is not None:
        options = await failed_identification_options(
            db, user_id, snapshot.identification, snapshot.job, legacy_unverified=item.legacy_unverified,
        )
        item.target.model = ComparisonModelVersion.model_validate(options["model"])
        current_model = options["current_model"]
        item.target.current_model = ComparisonModelVersion.model_validate(current_model) if current_model is not None else None
        item.input_unavailable_reason = options["input_unavailable_reason"]
        item.retry_unavailable_reason = options["retry_unavailable_reason"]
    elif (item.status == "FAILED" and snapshot.binary is not None and snapshot.repair is None
          and snapshot.job is not None and item.target is not None):
        original = snapshot.binary.model
        options = await binary_task_options(db, snapshot.binary, snapshot.job)
        item.target.model = ComparisonModelVersion.model_validate(public_model_snapshot(original, options["original_version_status"]))
        current = options["current_model"]
        if current is not None:
            item.target.current_model = ComparisonModelVersion.model_validate(current)
        item.input_unavailable_reason = options["input_unavailable_reason"]
        item.retry_unavailable_reason = options["retry_unavailable_reason"]
    elif item.kind not in ("vector_export", "pdf_report", "change_zip") and item.status == "FAILED" and item.retry_unavailable_reason is None:
        paths = tuple(path for path in (snapshot.image_path, snapshot.after_path) if path)
        model, version = snapshot.model, snapshot.version
        assert model is not None and version is not None
        db.expunge(model)
        db.expunge(version)
        await db.rollback()
        if not await asyncio.to_thread(_originals_available, paths):
            item.retry_unavailable_reason = _ORIGINAL_UNAVAILABLE
        else:
            decision = await inspect_version(model, version, _model_type(item.kind), get_model_asset_store(), exact=True)
            rejection = decision.rejection_for("retry_original")
            if rejection is not None:
                item.retry_unavailable_reason = rejection.message
    return TaskDetail(**item.model_dump(), attempts=attempts)


def can_view_task_notification(_is_admin: bool) -> bool:
    return True


async def resolve_task_notification(
    db: AsyncSession, task_id: int, user_id: int, *, kind: str,
) -> NotificationTarget | NotificationTaskTarget:
    if kind == "vector_export":
        vector = await vector_exports.get_for_task(db, user_id, task_id)
        if vector is None or vector.reason == vector_exports.SOURCE_DELETED:
            return NotificationTarget(status="deleted")
        return NotificationTaskTarget(task_id=task_id)
    if kind == "change_zip":
        export = await change_zip.get_for_task(db, user_id, task_id)
        if export is None or await get_history_by_id(db, export.result_id, user_id) is None:
            return NotificationTarget(status="deleted")
        return NotificationTaskTarget(task_id=task_id)
    if kind == "pdf_report":
        report = await pdf_reports.get_for_task(db, user_id, task_id)
        if report is None or not await pdf_reports.history_exists(db, user_id, report.source, report.result_id):
            return NotificationTarget(status="deleted")
        return NotificationTaskTarget(task_id=task_id)
    attempt_no = await queries.owned_task_attempt_number(db, user_id, task_id, kind)
    if attempt_no is None:
        return NotificationTarget(status="deleted")
    if kind == "identification":
        receipt = await request_for_attempt(db, user_id, task_id, attempt_no)
        if receipt is not None:
            return NotificationIdentificationTarget(task_id=task_id, request_id=str(receipt.request_id))
    return NotificationTaskTarget(task_id=task_id)
