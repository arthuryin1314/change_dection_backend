import asyncio
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from crud.change import results as crud_results
from crud.inference import jobs as crud_jobs
from crud.inference.jobs import ClassificationProgress
from crud.inference.worker_status import get_availability
from crud.personal_tasks.attempts import latest_comparison_attempt
from models.change_results import ChangeRequest, ChangeResult, has_saved_matrix
from models.inference_jobs import InferenceJob
from schemas.change.contracts import ChangePeriodProgress
from schemas.change.errors import IDENTIFICATION_EXECUTION_FAILED, INVALID_CHANGE_AREA
from schemas.change.status import FAILED, PROCESSING, SUCCEEDED
from services.change.cancellation import comparison_can_cancel, comparison_can_stop
from services.change.artifacts import ARTIFACT_FILES
from services.change.errors import ChangeResultError, deleted_submission, unbound_submission_error
from services.change.inputs import comparison_input_unavailable, submitted_image_snapshot
from services.change.mapping import mapping_actions, mapping_details, mapping_status, matrix_ready
from services.change.model_versions import comparison_versions
from services.model.task_versions import task_model_versions
from services.change.recovery import is_checking
from services.image.snapshots import normalize_image_snapshot
from services.identification.artifacts import ArtifactCheck, check_artifacts
from services.inference.errors import FAILURE_MESSAGES, inference_failure_message
from services.inference.progress import wait_reason
from services.model.availability import VersionDecision
from services.personal_tasks.attempts import stop_progress
from schemas.model.classification import ordered_class_definitions
from utils.web.errors import CLASSIFICATION_AREA_ERROR_MESSAGE, INTERNAL_ERROR_MESSAGE


def format_timestamp(value):
    return value.isoformat() if value is not None else None


def _normalize_snapshot(snapshot):
    if not isinstance(snapshot, dict):
        return snapshot
    normalized = dict(snapshot)
    if snapshot.get("area_failure_detail") is not None:
        normalized["area_failure_detail"] = CLASSIFICATION_AREA_ERROR_MESSAGE
    source = snapshot.get("source")
    if "source_model_id" in snapshot:
        model = source.get("model") if isinstance(source, dict) else None
        normalized["source_model_id"] = model["id"] if isinstance(model, dict) and "version_id" in model else None
    if not isinstance(source, dict):
        return normalized
    image = source.get("image")
    if not isinstance(image, dict):
        return normalized
    normalized_source = dict(source)
    normalized_image = normalize_image_snapshot(image)
    fields = ("capture_date", "satellite", "raster_resolution", "crs", "width", "height")
    for field in fields:
        normalized_image.setdefault(field, None)
    normalized_source["image"] = normalized_image
    normalized["source"] = normalized_source
    return normalized


def period_status(row: ChangeResult, period: str) -> dict:
    result_id = getattr(row, f"{period}_result_id")
    identity = getattr(row, f"{period}_identity_sha256")
    if result_id is not None:
        data = {
            "status": "SUCCEEDED",
            "result_id": result_id,
            "identity_sha256": identity,
        }
        if row.status in ("STOPPING", "STOPPED"):
            data["task_status"] = "SUCCEEDED"
        return data
    if row.status in ("STOPPING", "STOPPED"):
        return {"status": "PENDING", "task_status": row.status}
    phase = row.phase
    if phase == f"ENSURING_{period.upper()}" and "result_id" not in row.submitted_inputs.get(period, {}):
        return {"status": "PROCESSING"}
    return {"status": "PENDING"}


def _serialize_transition(row) -> dict | None:
    snapshot = getattr(row, "transition_snapshot", None)
    if isinstance(snapshot, dict):
        return dict(snapshot)
    values = {
        "classification_scheme_version": getattr(
            row, "classification_scheme_version", None
        ),
        "nodata_value": getattr(row, "nodata_value", None),
        "transition_pixel_counts": getattr(row, "transition_pixel_counts", None),
        "transition_area_m2": getattr(row, "transition_area_m2", None),
        "unchanged_pixel_count": getattr(row, "unchanged_pixel_count", None),
        "unchanged_area_m2": getattr(row, "unchanged_area_m2", None),
        "nodata_pixel_count": getattr(row, "nodata_pixel_count", None),
        "nodata_area_m2": getattr(row, "nodata_area_m2", None),
    }
    if all(value is None for value in values.values()):
        return None
    return values


def serialize_result(row, request_id: str, periods: dict | None = None) -> dict:
    model = row.submitted_inputs.get("model", {})
    ready = matrix_ready(row)
    data = {
        "result_id": row.id,
        "request_id": request_id,
        "status": row.status,
        "phase": row.phase,
        "matrix_status": "READY" if ready else "NOT_READY",
        **mapping_actions(row),
        "inputs": {
            "before_image_id": row.submitted_inputs.get("before_image_id", row.before_image_id),
            "after_image_id": row.submitted_inputs.get("after_image_id", row.after_image_id),
            "model_id": model["id"] if "version_id" in model else None,
            **row.submitted_inputs.get("content_versions", {}),
        },
        "periods": periods if periods is not None else {
            "before": period_status(row, "before"),
            "after": period_status(row, "after"),
        },
        "started_at": format_timestamp(row.started_at),
        "heartbeat_at": format_timestamp(row.heartbeat_at),
        "completed_at": format_timestamp(row.completed_at),
    }
    if ready:
        transition = _serialize_transition(row)
        artifacts = serialize_artifacts(row)
        data.update(
            {
                "classes": ordered_class_definitions(),
                "before": _normalize_snapshot(row.before_snapshot),
                "after": _normalize_snapshot(row.after_snapshot),
                "matrix_m2": row.matrix_m2,
                "common_valid_area_m2": row.common_valid_area_m2,
                "transition": transition,
                "artifacts": artifacts,
                "before_window": row.before_window,
                "after_window": row.after_window,
                "analysis": {
                    "calculation_version": row.calculation_version,
                    "grid_policy_version": row.grid_policy_version,
                    "identity_sha256": row.analysis_identity_sha256,
                    "resolution": (row.analysis_metadata or {}).get("resolution"),
                    **{key: value for key, value in (row.analysis_metadata or {}).items() if key != "source_file_signatures"},
                },
                "calculated_at": format_timestamp(row.calculated_at),
            }
        )
        grid_values = (
            row.crs,
            row.transform,
            row.raster_width,
            row.raster_height,
            row.bounds,
        )
        if all(value is not None for value in grid_values):
            data["grid"] = {
                "crs": row.crs,
                "transform": row.transform,
                "width": row.raster_width,
                "height": row.raster_height,
                "bounds": row.bounds,
            }
    if row.status == FAILED:
        data.update(
            {
                "error_code": row.error_code,
                "error_message": INTERNAL_ERROR_MESSAGE if (row.error_http_status or 0) >= 500 else row.error_message,
                "error_data": _serialize_failure(row.error_data, data["periods"]),
            }
        )
    return data


def serialize_artifacts(row) -> dict | None:
    metadata = getattr(row, "artifact_metadata", None)
    if not isinstance(metadata, dict):
        return None
    result = {}
    for name, value in metadata.items():
        if name not in ARTIFACT_FILES or not isinstance(value, dict):
            continue
        item = dict(value)
        filename = item.get("filename")
        if isinstance(filename, str):
            item["url"] = f"/api/change-results/{row.request_id}/artifacts/{filename}"
        result[name] = item
    return {"artifact_version": metadata.get("artifact_version"), **result}


def _history_result_status(row) -> str:
    if row.matrix_m2 is None or row.calculated_at is None:
        return "INCOMPLETE"
    return "AVAILABLE"


def _history_model_reference(row: ChangeResult) -> dict:
    model = row.submitted_inputs.get("model", {})
    if "version_id" in model or model.get("name"):
        return model
    for snapshot in (row.before_snapshot, row.after_snapshot):
        if isinstance(snapshot, dict):
            source = snapshot.get("source")
            if isinstance(source, dict) and isinstance(source.get("model"), dict):
                recorded = source["model"]
                return {"name": recorded.get("name"), "version": recorded.get("version")}
    return model


def _serialize_history_item(row, model: dict) -> dict:
    return {
        "result_id": row.id,
        "request_id": row.request_id,
        "completed_at": format_timestamp(row.completed_at),
        "calculated_at": format_timestamp(row.calculated_at),
        "matrix_status": "READY" if matrix_ready(row) else "NOT_READY",
        "mapping_status": mapping_status(row),
        "result_status": _history_result_status(row),
        "model_available": model["status"] == "CURRENT",
        "model": model,
        "before": _normalize_snapshot(row.before_snapshot),
        "after": _normalize_snapshot(row.after_snapshot),
    }


async def get_current_submission(
    db: AsyncSession, request_id: str, user_id: int,
) -> tuple[ChangeRequest | None, ChangeResult]:
    binding, row = await crud_results.get_request_submission(db, request_id, user_id)
    if row is None and binding is not None:
        raise unbound_submission_error(binding)
    if row is not None and row.phase == "MERGED":
        raise deleted_submission(request_id)
    if row is None:
        raise ChangeResultError(404, "暂未找到这次变化分析的结果，请核对任务状态，先不要重复提交")
    return binding, row


def public_period_failure(code: str) -> dict:
    return {"code": code, "message": inference_failure_message(code, binary=False)}


def with_period_failure_reasons(summary: str, periods: dict) -> str:
    details = [f"{label}：{inference_failure_message(periods[period]['code'], binary=False)}"
               for period, label in (("before", "前期"), ("after", "后期")) if period in periods]
    return "。".join((summary, *details))


def live_period_status(
    row: ChangeResult, period: str, live: ClassificationProgress | None, *, show_failures: bool = True,
) -> dict:
    data = period_status(row, period)
    if live is None:
        return data
    if live.status == SUCCEEDED:
        selected = row.submitted_inputs[period]
        data.update(status=SUCCEEDED, result_id=selected["result_id"], identity_sha256=selected["identity_sha256"])
    else:
        processing = live.status == PROCESSING and live.task_status != "QUEUED"
        data = {"status": PROCESSING if processing else "PENDING"}
    if show_failures or live.task_status not in (FAILED, "TIMEOUT"):
        data["task_status"] = live.task_status
    if live.task_status == "RUNNING":
        data["execution_stage"] = live.execution_stage
    if show_failures and live.task_status in (FAILED, "TIMEOUT") and live.failure_code is not None:
        data["failure"] = public_period_failure(live.failure_code)
        if live.job is not None and live.job.last_execution_stage is not None:
            data["execution_stage"] = live.job.last_execution_stage
    return data


def apply_period_source(row: ChangeResult, binding: ChangeRequest | None, period: str, data: dict) -> None:
    if binding is not None:
        data["source"] = getattr(binding, f"{period}_source")
    if row.status == SUCCEEDED and data["status"] == SUCCEEDED and data.get("source") is not None:
        data["task_status"] = SUCCEEDED


async def _live_periods(
    db: AsyncSession, row: ChangeResult, *, with_artifacts: bool = False, show_failures: bool = True,
) -> tuple[dict, dict[str, InferenceJob | None]]:
    use_frozen_periods = row.status in ("STOPPING", "STOPPED")
    # Only the results frozen at the stop can contribute details to the old attempt.
    selected = {
        period: getattr(row, f"{period}_result_id") if use_frozen_periods else row.submitted_inputs.get(period, {}).get("result_id")
        for period in ("before", "after")
    }
    progress = await crud_jobs.get_classification_progress(
        db, row.user_id,
        {result_id for result_id in selected.values() if result_id is not None},
    )
    periods = {}
    jobs = {}
    for period, result_id in selected.items():
        live = progress.get(result_id)
        data = period_status(row, period) if use_frozen_periods else live_period_status(row, period, live, show_failures=show_failures)
        jobs[period] = live.job if not use_frozen_periods and live is not None and live.status == PROCESSING else None
        if live is not None:
            if live.record is not None and with_artifacts:
                metadata = row.submitted_inputs.get("snapshot_metadata", {}).get(period)
                if metadata is not None:
                    original_model = row.submitted_inputs.get("model", {})
                    data["result_source"] = {
                        "image": submitted_image_snapshot(row.submitted_inputs[f"{period}_image_id"], metadata),
                        "model": {key: original_model[key] for key in ("id", "name", "version", "version_id")
                                  if key in original_model},
                    }
                if live.status == SUCCEEDED:
                    artifact_check = await asyncio.to_thread(check_artifacts, live.record)
                    data.update(
                        artifact_check=artifact_check.to_dict(), area_status=live.record.area_status,
                        class_area_m2=live.record.class_area_m2, classes=ordered_class_definitions(),
                    )
        periods[period] = data
    return periods, jobs


async def snapshot_failure_periods(db: AsyncSession, row: ChangeResult, errors: dict) -> dict:
    periods, _ = await _live_periods(db, row)
    for period, error in errors.get("periods", {}).items():
        # The poll may already have seen a failure whose shared job was requeued.
        code = error["reason"].partition(": ")[0]
        if code in FAILURE_MESSAGES or "failure" not in periods[period]:
            public_code = code if code in FAILURE_MESSAGES else IDENTIFICATION_EXECUTION_FAILED
            data = {
                "status": "PENDING",
                "task_status": "TIMEOUT" if code == "TIMEOUT" else FAILED,
                "failure": public_period_failure(public_code),
            }
            if periods[period].get("failure", {}).get("code") == public_code and "execution_stage" in periods[period]:
                data["execution_stage"] = periods[period]["execution_stage"]
            periods[period] = data
    return {**errors, "period_progress": periods, "last_phase": row.phase}


def _serialize_failure(errors: dict | None, periods: dict) -> dict:
    stored = errors or {}
    data = {key: stored[key] for key in ("retryable", "trace_id", "merged_into", "error_code") if key in stored}
    if stored.get("reason_code") == INVALID_CHANGE_AREA:
        data["reason_code"] = INVALID_CHANGE_AREA
    if data.get("retryable") is True:
        data.update(actions=["retry"], auto_retry=False)
    legacy = stored.get("periods", {})
    failures = {}
    for period, progress in periods.items():
        failure = dict(progress)
        if "failure" in progress:
            detail = progress["failure"]
            failure.update(status=progress["task_status"], reason=f"{detail['code']}: {detail['message']}")
        elif period in legacy:
            failure.update(status=FAILED, reason="其中一期地物识别失败，无法继续对比，请查看任务详情")
        failures[period] = failure
    data["periods"] = failures
    return data


async def serialize_request(
    db: AsyncSession, row: ChangeResult, request_id: str, binding: ChangeRequest | None,
) -> dict:
    periods_can_cancel = False
    if row.status == PROCESSING:
        progress, jobs = await _live_periods(db, row, with_artifacts=True, show_failures=False)
        periods_can_cancel = comparison_can_cancel(row, jobs["before"], jobs["after"])
        active_periods = [period for period in progress.values() if period.get("task_status") in ("QUEUED", "RUNNING")]
        if active_periods:
            availability = await get_availability(db)
            for period in active_periods:
                reason = wait_reason(period["task_status"], period.get("execution_stage"), availability)
                if reason is not None:
                    period["wait_reason"] = reason
    elif row.status in ("STOPPING", "STOPPED"):
        progress, _ = await _live_periods(db, row, with_artifacts=True)
    else:
        stored_error = row.error_data or {}
        progress = stored_error.get("period_progress", {}) if row.status == FAILED else {}
    if row.status == FAILED and not has_saved_matrix(row) and isinstance(row.submitted_inputs.get("snapshot_metadata"), dict):
        live, _ = await _live_periods(db, row, with_artifacts=True)
        progress = {
            period: {
                **progress.get(period, period_status(row, period)),
                **{key: value for key, value in live[period].items() if key in (
                    "artifact_check", "result_source", "area_status", "class_area_m2", "classes",
                )},
            }
            for period in ("before", "after")
        }
    periods = {}
    for period in ("before", "after"):
        data = dict(progress[period]) if period in progress else period_status(row, period)
        if "failure" in data:
            data["failure"] = public_period_failure(data["failure"]["code"])
        apply_period_source(row, binding, period, data)
        fields = {key: value for key, value in data.items() if value is not None or key == "identity_sha256"}
        periods[period] = ChangePeriodProgress.model_validate(fields).model_dump(exclude_unset=True)
    data = serialize_result(row, request_id, periods)
    selection = binding.selection if binding is not None and binding.selection is not None else {}
    data["canonical_request_id"] = row.request_id
    if row.request_id == request_id:
        data["disposition"] = "ACCEPTED"
    else:
        data["disposition"] = selection.get("disposition", "MERGED")
    latest = await latest_comparison_attempt(db, row.user_id, row.id)
    data["task_id"] = latest.task_id if latest is not None else None
    data["current_attempt_no"] = latest.attempt_no if latest is not None else None
    data["latest_request_id"] = latest.request_id if latest is not None and latest.result_id != row.id else request_id
    data["can_cancel"] = (latest is not None and latest.result_id == row.id and not latest.legacy_unverified
                          and latest.status == "PROCESSING" and periods_can_cancel)
    current = latest if latest is not None and latest.result_id == row.id else None
    data.update(stop_progress(current, can_stop=(
        current is not None and not current.legacy_unverified and current.status == "PROCESSING"
        and comparison_can_stop(row, can_cancel=periods_can_cancel)
    )).model_dump(mode="json"))
    reference = row.submitted_inputs.get("model", {})
    if row.status == FAILED and not has_saved_matrix(row):
        model, current_model, decision = await task_model_versions(db, reference, "land-cover")
        data.update(model=model, current_model=current_model, retry_unavailable_reason=retry_unavailable_reason(row, decision))
    else:
        [model] = await comparison_versions(db, [reference])
        data["model"] = model
        if has_saved_matrix(row) and row.status == FAILED:
            data.update(retryable=False, retry_unavailable_reason=retry_unavailable_reason(row, None))
    data["inputs"].update({key: value for key, value in selection.items() if key != "disposition"})
    if row.status == PROCESSING:
        data["checking"] = is_checking(row, stale=row.heartbeat_at <= datetime.now(timezone.utc) - crud_results.STALE_AFTER)
    if data["matrix_status"] == "READY":
        await _append_mapping_details(row, data)
        await _append_snapshot_artifacts(db, row, data, live=progress if row.status == PROCESSING else None)
    return data


def retry_unavailable_reason(row: ChangeResult, decision: VersionDecision | None) -> str | None:
    if has_saved_matrix(row):
        return "转移矩阵已保存，请查看原结果的制图状态。"
    if decision is None or (row.error_data or {}).get("retryable") is False:
        return "原任务已无法继续，请核对影像和模型后新建任务。"
    rejection = decision.rejection_for("retry_original")
    return rejection.message if rejection is not None else None


async def _append_snapshot_artifacts(db: AsyncSession, row: ChangeResult, data: dict, *, live: dict | None = None) -> None:
    if not isinstance(row.submitted_inputs.get("snapshot_metadata"), dict):
        return
    if live is None:
        live, _ = await _live_periods(db, row, with_artifacts=True)
    for period in ("before", "after"):
        snapshot = data[period]
        if isinstance(snapshot, dict):
            snapshot["artifact_check"] = live[period].get("artifact_check", ArtifactCheck("UNVERIFIED").to_dict())
            if snapshot.get("class_area_m2") is None and live[period].get("class_area_m2") is not None:
                snapshot.update(area_status=live[period]["area_status"], class_area_m2=live[period]["class_area_m2"])


async def _append_mapping_details(row: ChangeResult, data: dict) -> None:
    details = await mapping_details(row)
    data.update(details)
    artifacts = data["artifacts"]
    files = details.get("mapping_files", {})
    if artifacts is not None:
        for kind, (filename, _) in ARTIFACT_FILES.items():
            if files.get(filename) in ("MISSING", "CHANGED", "UNREADABLE"):
                artifacts.pop(kind, None)


async def get_request_response(db: AsyncSession, request_id: str, user_id: int) -> tuple[int, str, dict]:
    binding, row = await get_current_submission(db, request_id, user_id)
    data = await serialize_request(db, row, request_id, binding)
    if row.status == PROCESSING:
        return 202, "变化分析处理中", data
    if row.status == "STOPPING":
        return 202, "变化分析正在停止", data
    if row.status == "STOPPED":
        return 200, "变化分析已停止", data
    if row.status == FAILED and has_saved_matrix(row):
        return 200, "转移矩阵已保存，制图待补齐", data
    if row.status == FAILED:
        status = row.error_http_status
        assert status is not None and row.error_message is not None
        failure = data["error_data"]
        failure.update(request_id=request_id, result_id=row.id, status=row.status, phase=row.phase,
                       error_code=row.error_code)
        failure.update({key: data[key] for key in (
            "inputs", "task_id", "latest_request_id", "model", "current_model", "retry_unavailable_reason",
            "disposition", "canonical_request_id", "can_cancel",
        )})
        if failure["latest_request_id"] == request_id:
            unavailable = await comparison_input_unavailable(db, user_id, row.submitted_inputs)
            if unavailable is not None:
                failure.update(input_unavailable_reason=unavailable, retry_unavailable_reason=unavailable)
        return status, data["error_message"], failure
    return 200, "排队任务已取消" if row.status == "CANCELLED" else "变化分析完成", data


async def list_history(db: AsyncSession, user_id: int, page: int, page_size: int) -> dict:
    rows, total = await crud_results.list_history(
        db,
        user_id,
        offset=(page - 1) * page_size,
        limit=page_size,
    )
    models = await comparison_versions(db, [_history_model_reference(row) for row in rows])
    return {
        "items": [_serialize_history_item(row, model) for row, model in zip(rows, models, strict=True)],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


async def get_history(db: AsyncSession, result_id: int, user_id: int) -> dict:
    row = await crud_results.get_history_by_id(db, result_id, user_id)
    if row is None:
        raise ChangeResultError(404, "历史记录不存在或无权访问")
    if _history_result_status(row) == "INCOMPLETE":
        raise ChangeResultError(
            409,
            "这条变化历史的数据不完整，请联系开发人员",
            {"result_id": result_id, "status": "INCOMPLETE"},
        )
    data = serialize_result(row, row.request_id)
    await _append_mapping_details(row, data)
    await _append_snapshot_artifacts(db, row, data)
    [model] = await comparison_versions(db, [_history_model_reference(row)])
    data.update(model=model, model_available=model["status"] == "CURRENT")
    return data


async def get_downloadable_history(db: AsyncSession, result_id: int, user_id: int) -> ChangeResult:
    row = await crud_results.get_history_by_id(db, result_id, user_id)
    if row is None:
        raise ChangeResultError(404, "历史记录不存在或无权访问")
    return row


async def get_downloadable_result(db: AsyncSession, request_id: str, user_id: int) -> ChangeResult:
    row = await crud_results.get_by_request(db, request_id, user_id)
    if row is None or (row.status != SUCCEEDED and not has_saved_matrix(row)):
        raise ChangeResultError(404, "暂未找到已完成的变化结果，请先查看检测进度或到“变化历史”核对")
    return row


async def get_artifact_metadata(db: AsyncSession, request_id: str, user_id: int) -> dict | None:
    row = await crud_results.get_by_request(db, request_id, user_id)
    if row is None:
        raise ChangeResultError(404, "未找到这次变化结果，请到“变化历史”核对")
    if row.status != SUCCEEDED:
        raise ChangeResultError(409, "制图成果尚不可用，请查看任务进度", {
            "error_code": "RESULT_NOT_READY", "status": row.status, "request_id": request_id,
            "mapping_status": mapping_status(row),
            "actions": ["check_status"],
        })
    return serialize_artifacts(row)
