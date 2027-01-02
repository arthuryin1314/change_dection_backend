import asyncio
import math
from typing import TYPE_CHECKING, Any
from uuid import UUID

from pyproj import CRS
from pyproj.exceptions import CRSError as ProjectionError
from rasterio._err import CPLE_BaseError
from rasterio.errors import CRSError
from rasterio.warp import transform_bounds
from sqlalchemy.ext.asyncio import AsyncSession

from crud.identification import results as crud_results
from crud.identification import requests
from crud.inference import jobs as crud_jobs
from crud.model import catalog as crud_catalog
from crud.personal_tasks.attempts import current_identification_attempt, find_identification_attempt
from models.classification_results import ClassificationResult
from models.identification_requests import IdentificationRequest
from models.personal_tasks import PersonalTaskAttempt
from models.system_models import SystemModel, SystemModelVersion
from schemas.identification.contracts import CreateIdentificationResultRequest, RetryIdentificationResultRequest
from schemas.identification.status import SUCCEEDED
from services.image.snapshots import normalize_image_snapshot
from services.identification.admission import deleted_submission, rejection_error, retry_result
from services.identification.artifacts import check_artifacts
from services.identification.errors import IdentificationNotFoundError
from services.identification.retry_options import failed_identification_options
from services.inference.errors import identification_failure_detail, inference_failure_message
from services.inference.progress import get_wait_reason
from services.model.availability import assess_version
from services.model.task_versions import inspect_saved_versions, model_version_pair, public_model_snapshot, task_model_versions
from services.personal_tasks.attempts import stop_progress
from schemas.model.classification import ordered_class_definitions
from utils.web.errors import CLASSIFICATION_AREA_ERROR_MESSAGE

if TYPE_CHECKING:
    from services.inference.queue import QueuedInferenceRuntime


def _iso(value):
    return value.isoformat() if value is not None else None


def _registry_source_ids(row: ClassificationResult) -> tuple[int, int] | None:
    if row.source_snapshot is None:
        return None
    return model_version_pair(row.source_snapshot["model"])


async def _load_registry_source(
    db: AsyncSession, row: ClassificationResult,
) -> tuple[SystemModel | None, SystemModelVersion | None]:
    reference = _registry_source_ids(row)
    if reference is None:
        return None, None
    model_id, version_id = reference
    model, version = await crud_catalog.get_model_and_version(db, model_id, version_id=version_id)
    if model is None:
        # Keep version metadata available for old snapshots with a missing model.
        version = await crud_catalog.get_version(db, version_id)
    return model, version


def _serialize_source_for_user(
    row: ClassificationResult, is_admin: bool, model: SystemModel | None, version: SystemModelVersion | None,
) -> tuple[dict | None, bool]:
    source = row.source_snapshot
    if source is None:
        return None, False
    image = source["image"]
    image_snapshot = (
        normalize_image_snapshot(image)
        if any(key in image for key in ("resolution", "resolution_x", "resolution_y"))
        else dict(image)
    )
    model_snapshot = source["model"]
    registry_model = "version_id" in model_snapshot
    model_available = (
        registry_model and model is not None and assess_version(model, version, "land-cover").status == "CURRENT"
    )
    if not is_admin:
        model_snapshot = {
            key: value for key, value in model_snapshot.items() if key in ("id", "name", "version_id", "version")
        }
    elif registry_model:
        # Older snapshots can omit identity fields. Fill them from the version saved with the result.
        model_snapshot = dict(model_snapshot)
        if version is not None:
            for key in ("image_digest", "code_config_sha256", "weight_sha256", "package_sha256"):
                if key not in model_snapshot:
                    model_snapshot[key] = getattr(version, key)
    else:
        return {**source, "image": image_snapshot}, model_available
    return {"image": image_snapshot, "model": model_snapshot}, model_available


def _serialize_result_for_user(
    row: ClassificationResult, is_admin: bool, model: SystemModel | None, version: SystemModelVersion | None,
) -> dict:
    source, model_available = _serialize_source_for_user(row, is_admin, model, version)
    source_model_id = source["model"]["id"] if source is not None and "version_id" in source["model"] else None
    status = row.status
    data: dict[str, Any] = {
        "result_id": row.id,
        "status": status,
        "source_image_id": row.source_image_id,
        "source_model_id": source_model_id,
        "model_available": model_available,
        "source": source,
        "identity_sha256": row.identity_sha256,
        "image_content_sha256": row.image_content_sha256,
        "weight_content_sha256": row.weight_content_sha256,
        "inference_parameters": row.inference_parameters,
        "classification_scheme_version": row.classification_scheme_version,
        "classes": ordered_class_definitions(),
        "pipeline_version": row.pipeline_version,
        "grid_policy_version": row.grid_policy_version,
        "started_at": _iso(row.started_at),
        "completed_at": _iso(row.completed_at),
        "failure_detail": identification_failure_detail(row.failure_detail),
        "area_status": row.area_status,
        "class_area_m2": row.class_area_m2,
        "area_completed_at": _iso(row.area_completed_at),
        "area_failure_detail": CLASSIFICATION_AREA_ERROR_MESSAGE if row.area_failure_detail is not None else None,
    }
    if status == SUCCEEDED:
        data["grid"] = {
            "crs": row.crs,
            "transform": row.transform,
            "width": row.raster_width,
            "height": row.raster_height,
            "resolution": row.resolution,
            "bounds": row.bounds,
        }
    if not is_admin:
        data.pop("weight_content_sha256")
        data["inference_parameters"] = {
            key: value for key, value in row.inference_parameters.items() if key != "package_sha256"
        }
    return data


def _crs_label(value: str | None) -> str:
    if value is None:
        return "未记录"
    try:
        crs = CRS.from_user_input(value)
        epsg = crs.to_epsg()
        return f"EPSG:{epsg} · {crs.name}" if epsg is not None else crs.name
    except ProjectionError:
        return "无法识别的坐标系"


async def list_history(db: AsyncSession, user_id: int, is_admin: bool, page: int, page_size: int) -> dict:
    rows, total = await crud_results.list_succeeded_history(
        db, user_id, offset=(page - 1) * page_size, limit=page_size,
    )
    references = {reference for row in rows if (reference := _registry_source_ids(row)) is not None}
    models, versions, decisions = await inspect_saved_versions(db, references, "land-cover")
    items = []
    for row in rows:
        model, version = None, None
        status = "LEGACY_UNVERIFIED"
        if (reference := _registry_source_ids(row)) is not None:
            model_id, version_id = reference
            model, version = models.get(model_id), versions.get(version_id)
            status = decisions[reference].status
        source, _ = _serialize_source_for_user(row, is_admin, model, version)
        items.append({
            "result_id": row.id,
            "model_available": status == "CURRENT",
            "model": public_model_snapshot((row.source_snapshot or {}).get("model", {}), status),
            "source": source,
            "completed_at": _iso(row.completed_at),
            "area_status": row.area_status,
        })
    return {
        "items": items,
        "total": total,
        "page": page,
        "page_size": page_size,
    }


async def get_history(db: AsyncSession, result_id: str, user_id: int, is_admin: bool) -> dict:
    row = await crud_results.get_succeeded_history_by_id(
        db,
        result_id,
        user_id,
    )
    if row is None:
        raise IdentificationNotFoundError("历史记录不存在或无权访问")
    model, version = await _load_registry_source(db, row)
    data = _serialize_result_for_user(row, is_admin, model, version)
    reference = (row.source_snapshot or {}).get("model", {})
    data["model"], data["current_model"], _ = await task_model_versions(db, reference, "land-cover")
    data["model_available"] = data["model"]["status"] == "CURRENT"
    await _add_attempt_state(db, data, row, user_id)
    data["crs_label"] = await asyncio.to_thread(_crs_label, row.crs)
    artifacts = await asyncio.to_thread(check_artifacts, row)
    data["artifact_check"] = artifacts.to_dict()
    data["render_status"] = artifacts.status
    data["render_grid"] = None
    data["render_error"] = None
    if artifacts.status in ("AVAILABLE", "UNVERIFIED"):
        try:
            if row.crs is None or row.bounds is None:
                raise ValueError("缺少空间网格信息")
            bounds = await asyncio.to_thread(
                transform_bounds, row.crs, "EPSG:3857", *row.bounds, densify_pts=21,
            )
            left, bottom, right, top = bounds
            if not all(math.isfinite(value) for value in bounds) or left >= right or bottom >= top:
                raise ValueError("展示范围无效")
        except (CRSError, CPLE_BaseError, ValueError, TypeError):
            data["render_error"] = "系统无法根据已保存的定位信息显示分类图，请联系开发人员。"
        else:
            if artifacts.status == "AVAILABLE":
                data["render_grid"] = {"crs": "EPSG:3857", "bounds": list(bounds)}
    return data


async def _add_attempt_state(
    db: AsyncSession, data: dict, row: ClassificationResult, user_id: int, receipt: IdentificationRequest | None = None,
) -> tuple[bool, PersonalTaskAttempt | None]:
    data["image_content_version"] = (row.source_snapshot or {}).get("image_content_version")
    task_id: int | None
    attempt_no: int | None
    if receipt is None:
        attempt = await find_identification_attempt(db, user_id, row.id)
        if attempt is None:
            return False, None
        task_id, attempt_no = attempt.task_id, attempt.attempt_no
        receipt = await requests.request_for_attempt(db, user_id, task_id, attempt_no)
    else:
        task_id, attempt_no = receipt.task_id, receipt.attempt_no
    assert task_id is not None and attempt_no is not None
    current = await current_identification_attempt(db, user_id, task_id)
    if current is None:
        if receipt is not None:
            raise deleted_submission(receipt.request_id)
        return False, None
    task, latest_attempt = current
    latest = receipt
    if receipt is None or not receipt.is_primary or latest_attempt.attempt_no != attempt_no:
        latest = await requests.request_for_attempt(db, user_id, task_id, latest_attempt.attempt_no)
    if receipt is not None:
        data.update(receipt.selection or {}, request_id=str(receipt.request_id))
    data.update(task_id=task_id, attempt_no=attempt_no, current_attempt_no=latest_attempt.attempt_no,
                latest_result_id=latest_attempt.business_id, latest_request_id=str(latest.request_id) if latest is not None else None)
    is_current = latest_attempt.attempt_no == attempt_no
    return not task.legacy_unverified and is_current, latest_attempt if is_current else None


async def get_result(db: AsyncSession, result_id: str, user_id: int, is_admin: bool) -> dict:
    row = await crud_results.get_result_by_id(db, result_id, user_id)
    if row is None:
        raise IdentificationNotFoundError("未找到这条识别结果，请到“识别历史”核对")
    return await _result_progress(db, row, user_id, is_admin)


async def _result_progress(
    db: AsyncSession, row: ClassificationResult, user_id: int, is_admin: bool, receipt: IdentificationRequest | None = None,
) -> dict:
    model, version = await _load_registry_source(db, row)
    data = _serialize_result_for_user(row, is_admin, model, version)
    reference = (row.source_snapshot or {}).get("model", {})
    model_status = (assess_version(model, version, "land-cover", exact=True).status
                    if "version_id" in reference else "LEGACY_UNVERIFIED")
    data["model"] = public_model_snapshot(reference, model_status)
    current_attempt, attempt = await _add_attempt_state(db, data, row, user_id, receipt)
    data["can_cancel"] = False
    if attempt is not None and attempt.status in ("CANCELLED", "STOPPING", "STOPPED"):
        finished = _iso(attempt.finished_at)
        data.update(status=attempt.status, task_status=attempt.status, completed_at=finished,
                    updated_at=finished or _iso(attempt.stop_requested_at))
        data.update(stop_progress(attempt).model_dump(mode="json"))
        return data
    if row.status == SUCCEEDED:
        artifacts = await asyncio.to_thread(check_artifacts, row)
        data["artifact_check"] = artifacts.to_dict()
        data["render_status"] = artifacts.status
    job = await crud_jobs.get_classification_job(db, row.id)
    data.update(stop_progress(attempt, can_stop=(
        current_attempt and attempt is not None and attempt.status == "PROCESSING" and row.status == "PROCESSING"
        and job is not None and job.can_request_stop
    )).model_dump(mode="json"))
    updated_at = row.completed_at or row.heartbeat_at
    if job is not None:
        data["can_cancel"] = (current_attempt and attempt is not None and attempt.status == "PROCESSING"
                              and row.status == "PROCESSING" and job.can_cancel_queued)
        failure = None
        if job.failure is not None:
            code = job.failure["code"]
            failure = {"code": code, "message": inference_failure_message(code, binary=False)}
        data.update(task_status=job.status, failure=failure, execution_stage=job.last_execution_stage or job.execution_stage,
                    queue_position=await crud_jobs.get_queue_position(db, job))
        updated_at = max(updated_at, job.progress_updated_at)
        reason = await get_wait_reason(db, job)
        if reason is not None:
            data["wait_reason"] = reason
    data["updated_at"] = _iso(updated_at)
    if row.status == "FAILED":
        if current_attempt:
            data.update(await failed_identification_options(db, user_id, row, job, legacy_unverified=False))
        else:
            data.update(retryable=False, retry_unavailable_reason="请打开原任务核对最新尝试和可用操作")
    return data


async def get_request(db: AsyncSession, request_id: UUID, user_id: int, is_admin: bool) -> dict:
    match = await requests.get_request_with_result(db, user_id, request_id)
    if match is None:
        raise IdentificationNotFoundError(
            "尚未查到这次提交，请继续核对", request_id=str(request_id), error_code="IDENTIFICATION_REQUEST_UNKNOWN",
        )
    receipt, row = match
    if receipt.fingerprint is None:
        raise deleted_submission(request_id)
    if receipt.result_id is None:
        raise await rejection_error(db, receipt, verify_inputs=True)
    if row is None:
        raise deleted_submission(request_id)
    return await _result_progress(db, row, user_id, is_admin, receipt)


async def submit_background(
    db: AsyncSession, runtime: "QueuedInferenceRuntime", user_id: int, is_admin: bool, payload: CreateIdentificationResultRequest,
) -> dict:
    if payload.request_id is not None:
        await runtime.submit(
            db, payload.image_id, payload.model_id, user_id, repair_result_id=payload.repair_result_id, selection=payload,
        )
        return await get_request(db, payload.request_id, user_id, is_admin)
    options = {"repair_result_id": payload.repair_result_id} if payload.repair_result_id is not None else {}
    row, job = await runtime.submit(db, payload.image_id, payload.model_id, user_id, **options)
    assert job is not None
    data = {"result_id": row.id, "status": row.status, "task_status": job.status, "can_cancel": False}
    if job.status in ("QUEUED", "RUNNING") and row.status == "PROCESSING":
        is_current, attempt = await _add_attempt_state(db, data, row, user_id)
        data["can_cancel"] = is_current and attempt is not None and attempt.status == "PROCESSING" and job.can_cancel_queued
        data.update(stop_progress(attempt, can_stop=(
            is_current and attempt is not None and attempt.status == "PROCESSING" and job.can_request_stop
        )).model_dump(mode="json"))
    reason = await get_wait_reason(db, job)
    if reason is not None:
        data["wait_reason"] = reason
    return data


async def retry_background(
    db: AsyncSession, runtime: "QueuedInferenceRuntime", user_id: int, is_admin: bool, result_id: str,
    payload: RetryIdentificationResultRequest,
) -> dict:
    await retry_result(db, runtime, user_id, result_id, payload)
    return await get_request(db, payload.request_id, user_id, is_admin)
