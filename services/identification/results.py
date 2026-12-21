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

from crud.model import legacy as crud_ml_models
from crud.identification import results as crud_results
from crud.image import records as crud_images
from crud.inference import jobs as crud_jobs
from models.classification_results import ClassificationResult
from schemas.identification.status import FAILED, PROCESSING, SUCCEEDED
from services.identification.errors import (
    IdentificationConflictError,
    IdentificationInvalidError,
    IdentificationNotFoundError,
)
from services.identification.identity import ResultIdentity
from schemas.model.classification import inference_parameters, ordered_class_definitions
from utils.content_hash import ContentHash, resolve_content_sha256
from utils.gis.classification_storage import is_stored_classification_reusable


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
        raise IdentificationInvalidError("影像源文件不存在或不可访问")
    suffix = Path(model.weight_file_path).suffix.lower()
    if (
        model.model_type != "semantic_segmentation"
        or model.framework != "PyTorch"
        or suffix not in {".pth", ".pt"}
        or not os.path.isfile(model.weight_file_path)
    ):
        raise IdentificationInvalidError("模型不兼容")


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


def _serialize_result(row: ClassificationResult, invalidated: bool) -> dict:
    registry_model = row.source_snapshot is not None and "version_id" in row.source_snapshot["model"]
    status = FAILED if invalidated else row.status
    data: dict[str, Any] = {
        "result_id": row.id,
        "status": status,
        "source_image_id": row.source_image_id,
        "source_model_id": row.source_model_id,
        "model_available": registry_model or row.source_model_id is not None,
        "source": row.source_snapshot,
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
        "failure_detail": "识别结果文件缺失或损坏" if invalidated else row.failure_detail,
        "area_status": row.area_status,
        "class_area_m2": row.class_area_m2,
        "area_completed_at": _iso(row.area_completed_at),
        "area_failure_detail": row.area_failure_detail,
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
    return data


async def _serialize_result_for_user(
    db: AsyncSession, row: ClassificationResult, is_admin: bool, *, invalidated: bool = False,
) -> dict:
    data = _serialize_result(row, invalidated)
    if row.source_snapshot is not None and "version_id" in row.source_snapshot["model"]:
        source = row.source_snapshot
        model = dict(source["model"])
        # Older queue results only saved version_id/version. Resolve that exact
        # immutable version, never the model's current production identity.
        version, logical_model = await crud_results.get_registry_source(db, model["version_id"], model["id"])
        data["model_available"] = (
            logical_model is not None and version is not None
            and logical_model.production_version_id == version.id
            and version.status == "AVAILABLE" and version.image_digest is not None
        )
        if version is not None:
            for key in ("image_digest", "code_config_sha256", "weight_sha256", "package_sha256"):
                if key not in model:
                    model[key] = getattr(version, key)
        data["source"] = {"image": dict(source["image"]), "model": model}
        data["source_model_id"] = model["id"]
    if not is_admin:
        data.pop("weight_content_sha256")
        if data["area_failure_detail"] is not None:
            data["area_failure_detail"] = "面积统计失败，请联系管理员"
        data["inference_parameters"] = {
            key: value for key, value in row.inference_parameters.items() if key != "package_sha256"
        }
        if data["source"] is not None:
            model = data["source"]["model"]
            data["source"] = {"image": dict(data["source"]["image"]), "model": {
                key: value for key, value in model.items() if key in ("id", "name", "version_id", "version")
            }}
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


async def _serialize_history_item(db: AsyncSession, row: ClassificationResult, is_admin: bool) -> dict:
    detail = await _serialize_result_for_user(db, row, is_admin)
    return {
        "result_id": row.id,
        "model_available": detail["model_available"],
        "source": detail["source"],
        "completed_at": _iso(row.completed_at),
        "area_status": row.area_status,
    }


async def list_history(db: AsyncSession, user_id: int, is_admin: bool, page: int, page_size: int) -> dict:
    rows, total = await crud_results.list_succeeded_history(
        db, user_id, offset=(page - 1) * page_size, limit=page_size,
    )
    return {
        "items": [await _serialize_history_item(db, row, is_admin) for row in rows],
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
    data = await _serialize_result_for_user(db, row, is_admin)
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
            data["render_error"] = "分类图坐标系或范围无法转换为地图坐标，请检查空间网格信息"
        else:
            try:
                readable = await asyncio.to_thread(is_stored_classification_reusable, row)
            except TimeoutError:
                data["render_error"] = "分类图暂时繁忙，请稍后重试"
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
        raise IdentificationNotFoundError("影像不存在")
    model = await crud_ml_models.get_ml_model_by_id(db, model_id, user_id)
    if model is None:
        raise IdentificationNotFoundError("模型不存在")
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
        raise IdentificationConflictError(str(exc)) from exc
    data: dict[str, object] = {"status": resolution.status}
    if resolution.status == FAILED:
        data["failure_detail"] = resolution.reason
    if resolution.status == SUCCEEDED:
        assert resolution.row is not None
        data["result"] = await _serialize_result_for_user(db, resolution.row, is_admin)
    return data


async def get_result(db: AsyncSession, result_id: str, user_id: int, is_admin: bool) -> dict:
    row = await crud_results.get_result_by_id(db, result_id, user_id)
    if row is None:
        raise IdentificationNotFoundError("识别结果不存在")
    invalidated = False
    if row.status == SUCCEEDED and not await asyncio.to_thread(is_stored_classification_reusable, row):
        await crud_results.invalidate_succeeded_result(db, result_id, user_id)
        await db.commit()
        invalidated = True
    data = await _serialize_result_for_user(db, row, is_admin, invalidated=invalidated)
    job = await crud_jobs.get_classification_job(db, result_id)
    if job is not None:
        data.update(task_status=job.status, failure=job.failure)
    return data
