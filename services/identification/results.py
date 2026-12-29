import asyncio
import math
from typing import Any

from pyproj import CRS
from pyproj.exceptions import CRSError as ProjectionError
from rasterio._err import CPLE_BaseError
from rasterio.errors import CRSError
from rasterio.warp import transform_bounds
from sqlalchemy.ext.asyncio import AsyncSession

from crud.identification import results as crud_results
from crud.inference import jobs as crud_jobs
from crud.model import catalog as crud_catalog
from models.classification_results import ClassificationResult
from models.inference_jobs import InferenceJob
from models.system_models import SystemModel, SystemModelVersion
from schemas.identification.status import SUCCEEDED
from services.image.snapshots import normalize_image_snapshot
from services.identification.artifacts import check_artifacts
from services.identification.errors import IdentificationNotFoundError
from services.inference.errors import identification_failure_detail, inference_failure_message
from services.inference.progress import get_wait_reason
from services.model.availability import assess_version
from schemas.model.classification import ordered_class_definitions
from utils.web.errors import CLASSIFICATION_AREA_ERROR_MESSAGE


def _iso(value):
    return value.isoformat() if value is not None else None


def _registry_source_ids(row: ClassificationResult) -> tuple[int, int] | None:
    if row.source_snapshot is None:
        return None
    model = row.source_snapshot["model"]
    return (model["id"], model["version_id"]) if "version_id" in model else None


async def _load_registry_source(
    db: AsyncSession, row: ClassificationResult,
) -> tuple[SystemModel | None, SystemModelVersion | None]:
    reference = _registry_source_ids(row)
    if reference is None:
        return None, None
    model_id, version_id = reference
    version = await crud_catalog.get_version(db, version_id)
    model = await crud_catalog.get_system_model(db, model_id)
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
    models, versions = await crud_catalog.get_models_and_versions(db, references)
    items = []
    for row in rows:
        model, version = None, None
        if (reference := _registry_source_ids(row)) is not None:
            model_id, version_id = reference
            model, version = models.get(model_id), versions.get(version_id)
        source, model_available = _serialize_source_for_user(row, is_admin, model, version)
        items.append({
            "result_id": row.id,
            "model_available": model_available,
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


async def get_result(db: AsyncSession, result_id: str, user_id: int, is_admin: bool) -> dict:
    row = await crud_results.get_result_by_id(db, result_id, user_id)
    if row is None:
        raise IdentificationNotFoundError("未找到这条识别结果，请到“识别历史”核对")
    model, version = await _load_registry_source(db, row)
    data = _serialize_result_for_user(row, is_admin, model, version)
    if row.status == SUCCEEDED:
        artifacts = await asyncio.to_thread(check_artifacts, row)
        data["artifact_check"] = artifacts.to_dict()
        data["render_status"] = artifacts.status
    job = await crud_jobs.get_classification_job(db, result_id)
    if job is not None:
        failure = None
        if job.failure is not None:
            code = job.failure["code"]
            failure = {"code": code, "message": inference_failure_message(code, binary=False)}
        data.update(task_status=job.status, failure=failure)
        reason = await get_wait_reason(db, job)
        if reason is not None:
            data["wait_reason"] = reason
    return data


async def serialize_submission(db: AsyncSession, row: ClassificationResult, job: InferenceJob) -> dict:
    data = {"result_id": row.id, "status": row.status, "task_status": job.status}
    reason = await get_wait_reason(db, job)
    if reason is not None:
        data["wait_reason"] = reason
    return data
