import asyncio
import math
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pyproj import CRS
from pyproj.exceptions import CRSError as ProjectionError
from rasterio._err import CPLE_BaseError
from rasterio.errors import CRSError
from rasterio.warp import transform_bounds
from sqlalchemy.ext.asyncio import AsyncSession

from crud.identification import results as crud_results
from crud.image import records as crud_images
from crud.inference import jobs as crud_jobs
from crud.model import catalog as crud_catalog
from crud.model import legacy as crud_ml_models
from models.classification_results import ClassificationResult
from models.system_models import SystemModel, SystemModelVersion
from schemas.identification.status import FAILED, PROCESSING, SUCCEEDED
from services.identification.errors import (
    IdentificationBusyError,
    IdentificationInvalidError,
    IdentificationNotFoundError,
)
from services.identification.identity import ResultIdentity
from services.image.errors import IMAGE_FILE_UNAVAILABLE_MESSAGE, IMAGE_NOT_FOUND_MESSAGE
from services.inference.errors import identification_failure_detail, inference_failure_message
from schemas.model.classification import inference_parameters, ordered_class_definitions
from utils.content_hash import ContentHash, resolve_content_sha256
from utils.gis.classification_storage import is_stored_classification_reusable
from utils.web.errors import CLASSIFICATION_AREA_ERROR_MESSAGE


@dataclass(frozen=True)
class ContentHashSource:
    path: str
    cached_sha256: str | None
    cached_size: int | None
    cached_mtime_ns: int | None


@dataclass(frozen=True)
class IdentificationResolution:
    status: str
    row: ClassificationResult | None = None
    reason: str | None = None


def _validate_sources(image, model) -> None:
    if not image.img_path or not os.path.isfile(image.img_path):
        raise IdentificationInvalidError(IMAGE_FILE_UNAVAILABLE_MESSAGE)
    suffix = Path(model.weight_file_path).suffix.lower()
    if (
        model.model_type != "semantic_segmentation"
        or model.framework != "PyTorch"
        or suffix not in {".pth", ".pt"}
        or not os.path.isfile(model.weight_file_path)
    ):
        raise IdentificationInvalidError("这个模型无法用于地物识别，请换一个可用模型")


async def _calculate_content_hashes(
    image: ContentHashSource,
    model: ContentHashSource,
) -> tuple[ContentHash, ContentHash]:
    return await asyncio.gather(
        asyncio.to_thread(
            resolve_content_sha256,
            image.path,
            cached_sha256=image.cached_sha256,
            cached_size=image.cached_size,
            cached_mtime_ns=image.cached_mtime_ns,
        ),
        asyncio.to_thread(
            resolve_content_sha256,
            model.path,
            cached_sha256=model.cached_sha256,
            cached_size=model.cached_size,
            cached_mtime_ns=model.cached_mtime_ns,
        ),
    )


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
    model_available = row.source_model_id is not None
    if source is None:
        return None, model_available
    model_snapshot = source["model"]
    registry_model = "version_id" in model_snapshot
    if registry_model:
        model_available = (
            model is not None and version is not None and model.production_version_id == version.id
            and version.status == "AVAILABLE" and version.image_digest is not None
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
        return source, model_available
    return {"image": dict(source["image"]), "model": model_snapshot}, model_available


def _serialize_result_for_user(
    row: ClassificationResult, is_admin: bool, model: SystemModel | None, version: SystemModelVersion | None,
    *, invalidated: bool = False,
) -> dict:
    source, model_available = _serialize_source_for_user(row, is_admin, model, version)
    source_model_id = row.source_model_id
    if source is not None and "version_id" in source["model"]:
        source_model_id = source["model"]["id"]
    status = FAILED if invalidated else row.status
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
        "failure_detail": "已保存的识别结果文件缺失或损坏，请联系开发人员" if invalidated else identification_failure_detail(row.failure_detail),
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


def _history_render_status(row: ClassificationResult) -> str:
    if row.classes_path is None or row.valid_mask_path is None:
        return "UNAVAILABLE"
    if not Path(row.classes_path).is_file() or not Path(row.valid_mask_path).is_file():
        return "UNAVAILABLE"
    return "AVAILABLE"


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
    data["render_status"] = _history_render_status(row)
    data["render_grid"] = None
    data["render_error"] = None
    if data["render_status"] == "AVAILABLE":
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
            try:
                readable = await asyncio.to_thread(is_stored_classification_reusable, row)
            except TimeoutError:
                data["render_error"] = "分类图暂时打不开，请稍后刷新这条记录。"
            else:
                if readable:
                    data["render_grid"] = {"crs": "EPSG:3857", "bounds": list(bounds)}
                else:
                    data["render_status"] = "UNAVAILABLE"
    return data


async def resolve_identification_for_change(
    db: AsyncSession,
    *,
    user_id: int,
    image_id: int,
    model_id: int,
) -> IdentificationResolution:
    image = await crud_images.get_image_by_id(db, image_id, user_id)
    if image is None:
        raise IdentificationNotFoundError(IMAGE_NOT_FOUND_MESSAGE)
    model = await crud_ml_models.get_ml_model_by_id(db, model_id, user_id)
    if model is None:
        raise IdentificationNotFoundError("未找到所选模型，请重新选择模型")
    _validate_sources(image, model)

    image_source = ContentHashSource(
        path=image.img_path,
        cached_sha256=image.content_sha256,
        cached_size=image.content_sha256_size,
        cached_mtime_ns=image.content_sha256_mtime_ns,
    )
    model_source = ContentHashSource(
        path=model.weight_file_path,
        cached_sha256=model.weight_content_sha256,
        cached_size=model.weight_content_sha256_size,
        cached_mtime_ns=model.weight_content_sha256_mtime_ns,
    )
    source_image_id = image.id
    source_model_id = model.id
    await db.rollback()
    image_hash, weight_hash = await _calculate_content_hashes(
        image_source,
        model_source,
    )
    identity = ResultIdentity(
        user_id=user_id,
        image_content_sha256=image_hash.sha256,
        weight_content_sha256=weight_hash.sha256,
        inference_parameters=inference_parameters(),
    )
    row = await crud_results.get_result_by_identity(db, user_id, identity.sha256())
    if row is None:
        previous = await crud_results.get_latest_by_sources(
            db,
            user_id,
            source_image_id,
            source_model_id,
        )
        reason = "VERSION_MISMATCH" if previous is not None else "MISSING"
        return IdentificationResolution(status="MISSING", reason=reason)

    if row.status == PROCESSING:
        return IdentificationResolution(status=PROCESSING, row=row, reason=PROCESSING)
    if row.status == FAILED:
        return IdentificationResolution(status=FAILED, row=row, reason=row.failure_detail)
    if not await asyncio.to_thread(is_stored_classification_reusable, row):
        return IdentificationResolution(status="UNAVAILABLE", row=row, reason="UNAVAILABLE")
    return IdentificationResolution(status=SUCCEEDED, row=row)


async def resolve_result(
    db: AsyncSession,
    *,
    user_id: int,
    image_id: int,
    model_id: int,
    is_admin: bool,
) -> dict:
    try:
        resolution = await resolve_identification_for_change(
            db, user_id=user_id, image_id=image_id, model_id=model_id,
        )
    except TimeoutError as exc:
        raise IdentificationBusyError("暂时无法读取分类图来核对已有结果，请稍后重新查询，不要重复提交") from exc
    data: dict[str, object] = {"status": resolution.status}
    if resolution.status == FAILED:
        data["failure_detail"] = identification_failure_detail(resolution.reason)
    if resolution.status == SUCCEEDED:
        assert resolution.row is not None
        model, version = await _load_registry_source(db, resolution.row)
        data["result"] = _serialize_result_for_user(resolution.row, is_admin, model, version)
    return data


async def get_result(db: AsyncSession, result_id: str, user_id: int, is_admin: bool) -> dict:
    row = await crud_results.get_result_by_id(db, result_id, user_id)
    if row is None:
        raise IdentificationNotFoundError("未找到这条识别结果，请到“识别历史”核对")
    invalidated = False
    if row.status == SUCCEEDED:
        try:
            reusable = await asyncio.to_thread(is_stored_classification_reusable, row)
        except TimeoutError as exc:
            raise IdentificationBusyError("分类图已保存，暂时打不开。请稍后重新查看结果，无需重新识别", status=SUCCEEDED) from exc
        if not reusable:
            await crud_results.invalidate_succeeded_result(db, result_id, user_id)
            await db.commit()
            invalidated = True
    model, version = await _load_registry_source(db, row)
    data = _serialize_result_for_user(row, is_admin, model, version, invalidated=invalidated)
    job = await crud_jobs.get_classification_job(db, result_id)
    if job is not None:
        failure = None
        if job.failure is not None:
            code = job.failure["code"]
            failure = {"code": code, "message": inference_failure_message(code, binary=False)}
        data.update(task_status=job.status, failure=failure)
    return data
