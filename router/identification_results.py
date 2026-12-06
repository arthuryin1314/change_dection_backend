import asyncio
import logging
import math
import os
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Annotated
from uuid import uuid4

from affine import Affine
from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field
from pyproj import CRS
from pyproj.exceptions import CRSError as ProjectionError
from rasterio.errors import CRSError
from rasterio._err import CPLE_BaseError
from rasterio.warp import transform_bounds
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy import select
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from models.inference_jobs import InferenceJob
from models.system_models import SystemModel, SystemModelVersion
from models.users import User

from config.db_config import AsyncSessionLocal, get_db
from crud import classification_results as crud_results
from crud import images as crud_images
from crud import ml_models as crud_ml_models
from crud.identification_results import SqlAlchemyClaimStore
from services.classification_generation import GenerationRequest, run_generation
from services.history_deletion import (
    HistoryDeletionConfirmation,
    IdentificationDeletionPreview,
    confirm_history_deletion,
    preview_history_deletion,
)
from services.inference_runtime import InferenceRuntime, get_inference_runtime
from services.generation_lifecycle import SqlAlchemyGenerationLifecycle
from services.identification_results import (
    PROCESSING,
    SUCCEEDED,
    ResultIdentity,
    claim_identification_result,
)
from services.identification_vector_export import MissingIdentificationRasterError, export_identification_vector
from utils.classification_render import RenderBoundsError, render_classification_png
from utils.classification_result_lock import classification_result_lock
from utils.classification_contract import inference_parameters, ordered_class_definitions
from utils.classification_area import (
    summarize_classification_area_m2,
    validate_class_area_m2,
)
from utils.classification_storage import RasterGrid, StoredClassification, validate_stored_classification
from utils.content_hash import ContentHash, resolve_content_sha256
from utils.get_user_by_token import get_current_user
from utils.raster_vector_export import VectorFormat
from utils.response import api_response
from utils.result_source import result_source_snapshot


router = APIRouter(prefix="/api/identification-results", tags=["identification-results"])
logger = logging.getLogger(__name__)
RESULT_STORAGE_ROOT = Path(
    os.environ.get("CLASSIFICATION_RESULT_DIR", "uploads/classification_results")
)
_generation_tasks: dict[str, set[asyncio.Task]] = {}
# Rasterio/GDAL can make large temporary allocations while reading a result.
# Keep result reads serial so concurrent area, render and export requests cannot exhaust
# or destabilize the Uvicorn worker at the same time.
_classification_raster_semaphore = asyncio.Semaphore(1)


class CreateIdentificationResultRequest(BaseModel):
    image_id: int = Field(..., gt=0)
    model_id: int = Field(..., gt=0)


@dataclass(frozen=True)
class ContentHashSource:
    path: str
    cached_sha256: str | None
    cached_size: int | None
    cached_mtime_ns: int | None


@dataclass(frozen=True)
class IdentificationResolution:
    status: str
    row: object | None = None
    reason: str | None = None


def _validate_sources(image, model) -> None:
    if not image.img_path or not os.path.isfile(image.img_path):
        raise HTTPException(status_code=422, detail="影像源文件不存在或不可访问")
    suffix = Path(model.weight_file_path).suffix.lower()
    if (
        model.model_type != "semantic_segmentation"
        or model.framework != "PyTorch"
        or suffix not in {".pth", ".pt"}
        or not os.path.isfile(model.weight_file_path)
    ):
        raise HTTPException(status_code=422, detail="模型不兼容")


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


async def _resolve_source_hashes(db, image, model) -> tuple[str, str]:
    image_hash, weight_hash = await _calculate_content_hashes(
        ContentHashSource(
            path=image.img_path,
            cached_sha256=image.content_sha256,
            cached_size=image.content_sha256_size,
            cached_mtime_ns=image.content_sha256_mtime_ns,
        ),
        ContentHashSource(
            path=model.weight_file_path,
            cached_sha256=model.weight_content_sha256,
            cached_size=model.weight_content_sha256_size,
            cached_mtime_ns=model.weight_content_sha256_mtime_ns,
        ),
    )
    image.content_sha256 = image_hash.sha256
    image.content_sha256_size = image_hash.size
    image.content_sha256_mtime_ns = image_hash.mtime_ns
    model.weight_content_sha256 = weight_hash.sha256
    model.weight_content_sha256_size = weight_hash.size
    model.weight_content_sha256_mtime_ns = weight_hash.mtime_ns
    await db.flush()
    return image_hash.sha256, weight_hash.sha256


def _generation_done(result_id: str, task: asyncio.Task) -> None:
    tasks = _generation_tasks.get(result_id)
    if tasks is not None:
        tasks.discard(task)
        if not tasks:
            _generation_tasks.pop(result_id)
    if task.cancelled():
        return
    exception = task.exception()
    if exception is not None:
        logger.error(
            "完整分类结果生成失败: result_id=%s",
            result_id,
            exc_info=(type(exception), exception, exception.__traceback__),
        )


def _schedule_generation(
    request: GenerationRequest, lease_owner: str, runtime: InferenceRuntime
) -> None:
    lifecycle = SqlAlchemyGenerationLifecycle(
        AsyncSessionLocal,
        request.result_id,
        lease_owner,
    )
    task = asyncio.create_task(run_generation(request, lifecycle, runtime=runtime))
    _generation_tasks.setdefault(request.result_id, set()).add(task)
    task.add_done_callback(lambda done: _generation_done(request.result_id, done))


def _stored_grid(row) -> tuple[StoredClassification, RasterGrid] | None:
    if (
        row.classes_path is None
        or row.valid_mask_path is None
        or row.crs is None
        or row.transform is None
        or row.raster_width is None
        or row.raster_height is None
    ):
        return None
    directory = Path(row.classes_path).parent
    return (
        StoredClassification(
            directory=directory,
            classes_path=Path(row.classes_path),
            valid_mask_path=Path(row.valid_mask_path),
        ),
        RasterGrid(
            width=row.raster_width,
            height=row.raster_height,
            crs=row.crs,
            transform=Affine(*row.transform),
        ),
    )


def _row_is_reusable(row, *, timeout_seconds: float = 2, verify_pixels: bool = False) -> bool:
    stored_grid = _stored_grid(row)
    if stored_grid is None:
        return False
    with classification_result_lock(
        stored_grid[0].directory,
        timeout_seconds=timeout_seconds,
    ):
        return validate_stored_classification(*stored_grid, verify_pixels=verify_pixels)


async def is_result_reusable(db, result_id: str, user_id: int) -> bool:
    row = await crud_results.get_result_by_id(db, result_id, user_id)
    if row is None or row.status != SUCCEEDED:
        return False
    return await asyncio.to_thread(_row_is_reusable, row)


@router.post("")
async def create_identification_result(
    payload: CreateIdentificationResultRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
    runtime: InferenceRuntime = Depends(get_inference_runtime),
):
    runtime.ensure_available()
    if runtime.uses_model_registry:
        row, job = await runtime.submit(db, payload.image_id, payload.model_id, current_user.id)
        return api_response(200 if row.status == SUCCEEDED else 202, "识别成功" if row.status == SUCCEEDED else "识别任务已排队", {
            "result_id": row.id, "status": row.status, "task_status": job.status,
        })
    image = await crud_images.get_image_by_id(db, payload.image_id, current_user.id)
    if image is None:
        raise HTTPException(status_code=404, detail="影像不存在")
    model = await crud_ml_models.get_ml_model_by_id(db, payload.model_id, current_user.id)
    if model is None:
        raise HTTPException(status_code=404, detail="模型不存在")
    _validate_sources(image, model)

    image_sha256, weight_sha256 = await _resolve_source_hashes(db, image, model)
    identity = ResultIdentity(
        user_id=current_user.id,
        image_content_sha256=image_sha256,
        weight_content_sha256=weight_sha256,
        inference_parameters=inference_parameters(),
    )
    lease_owner = f"{os.getpid()}-{uuid4().hex}"
    store = SqlAlchemyClaimStore(
        db,
        source_image_id=image.id,
        source_model_id=model.id,
        source_snapshot=result_source_snapshot(
            image.id,
            image.image_name,
            model.id,
            model.model_name,
        ),
    )
    claim = await claim_identification_result(store, identity, lease_owner, _utc_now())
    await db.commit()

    if claim.record.status == SUCCEEDED:
        if await is_result_reusable(db, claim.record.result_id, current_user.id):
            return api_response(
                200,
                "识别结果已存在",
                {"result_id": claim.record.result_id, "status": SUCCEEDED},
            )
        await crud_results.invalidate_succeeded_result(
            db,
            claim.record.result_id,
            current_user.id,
        )
        await db.commit()
        claim = await claim_identification_result(store, identity, lease_owner, _utc_now())
        await db.commit()

    if claim.should_start:
        request = GenerationRequest(
            result_id=claim.record.result_id,
            image_path=image.img_path,
            image_sha256=image_sha256,
            weight_file_path=model.weight_file_path,
            weight_sha256=weight_sha256,
            inference_parameters=inference_parameters(),
            storage_root=RESULT_STORAGE_ROOT,
        )
        _schedule_generation(request, lease_owner, runtime)

    return api_response(
        202,
        "识别结果生成中",
        {"result_id": claim.record.result_id, "status": PROCESSING},
    )


def _utc_now():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


def _iso(value):
    return value.isoformat() if value is not None else None


def _serialize_result(row) -> dict:
    registry_model = row.source_snapshot is not None and "version_id" in row.source_snapshot["model"]
    data = {
        "result_id": row.id,
        "status": row.status,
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
        "failure_detail": row.failure_detail,
        "area_status": row.area_status,
        "class_area_m2": row.class_area_m2,
        "area_completed_at": _iso(row.area_completed_at),
        "area_failure_detail": row.area_failure_detail,
    }
    if row.status == SUCCEEDED:
        data["grid"] = {
            "crs": row.crs,
            "transform": row.transform,
            "width": row.raster_width,
            "height": row.raster_height,
            "resolution": row.resolution,
            "bounds": row.bounds,
        }
    return data


async def _serialize_result_for_user(db, row, is_admin: bool) -> dict:
    data = _serialize_result(row)
    if row.source_snapshot is not None and "version_id" in row.source_snapshot["model"]:
        source = row.source_snapshot
        model = dict(source["model"])
        # Older queue results only saved version_id/version. Resolve that exact
        # immutable version, never the model's current production identity.
        version = await db.get(SystemModelVersion, model["version_id"])
        logical_model = await db.get(SystemModel, model["id"])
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


def _history_render_status(row) -> str:
    if row.classes_path is None or row.valid_mask_path is None:
        return "UNAVAILABLE"
    if not Path(row.classes_path).is_file() or not Path(row.valid_mask_path).is_file():
        return "UNAVAILABLE"
    return "AVAILABLE"


async def _serialize_history_item(db, row, is_admin: bool) -> dict:
    detail = await _serialize_result_for_user(db, row, is_admin)
    return {
        "result_id": row.id,
        "model_available": detail["model_available"],
        "source": detail["source"],
        "completed_at": _iso(row.completed_at),
        "area_status": row.area_status,
    }


@router.get("/history")
async def list_identification_history(
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=100),
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    rows, total = await crud_results.list_succeeded_history(
        db,
        current_user.id,
        offset=(page - 1) * page_size,
        limit=page_size,
    )
    return api_response(
        200,
        "查询成功",
        {
            "items": [await _serialize_history_item(db, row, current_user.is_admin) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
        },
    )


@router.post("/history/delete-preview")
async def preview_identification_history_deletion(
    payload: IdentificationDeletionPreview,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    data = await preview_history_deletion(db, current_user.id, "identification", payload.result_ids)
    return api_response(200, "删除预览成功", data)


@router.post("/history/delete-confirm")
async def delete_identification_history(
    payload: HistoryDeletionConfirmation,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    data = await confirm_history_deletion(
        db, current_user.id, "identification", payload.confirmation_token, (RESULT_STORAGE_ROOT,),
    )
    return api_response(200, "删除已处理", data)


@router.get("/history/{result_id}")
async def get_identification_history(
    result_id: str,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    row = await crud_results.get_succeeded_history_by_id(
        db,
        result_id,
        current_user.id,
    )
    if row is None:
        raise HTTPException(status_code=404, detail="历史记录不存在或无权访问")
    data = await _serialize_result_for_user(db, row, current_user.is_admin)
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
            data["render_grid"] = {"crs": "EPSG:3857", "bounds": list(bounds)}
        except (CRSError, CPLE_BaseError, ValueError, TypeError):
            data["render_error"] = "分类图坐标系或范围无法转换为地图坐标，请检查空间网格信息"
    return api_response(200, "查询成功", data)


async def resolve_identification_for_change(
    db: AsyncSession,
    *,
    user_id: int,
    image_id: int,
    model_id: int,
) -> IdentificationResolution:
    image = await crud_images.get_image_by_id(db, image_id, user_id)
    if image is None:
        raise HTTPException(status_code=404, detail="影像不存在")
    model = await crud_ml_models.get_ml_model_by_id(db, model_id, user_id)
    if model is None:
        raise HTTPException(status_code=404, detail="模型不存在")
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
    source_snapshot = result_source_snapshot(
        image.id,
        image.image_name,
        model.id,
        model.model_name,
    )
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
    store = SqlAlchemyClaimStore(
        db,
        source_image_id=source_image_id,
        source_model_id=source_model_id,
        source_snapshot=source_snapshot,
    )
    matched = await store.get_by_identity(user_id, identity.sha256())
    if matched is None:
        previous = await crud_results.get_latest_by_sources(
            db,
            user_id,
            source_image_id,
            source_model_id,
        )
        reason = "VERSION_MISMATCH" if previous is not None else "MISSING"
        return IdentificationResolution(status="MISSING", reason=reason)

    row = await crud_results.get_result_by_id(db, matched.result_id, user_id)
    if row is None:
        return IdentificationResolution(status="MISSING", reason="MISSING")
    if row.status == PROCESSING:
        return IdentificationResolution(status=PROCESSING, row=row, reason=PROCESSING)
    if row.status == "FAILED":
        return IdentificationResolution(status="FAILED", row=row, reason=row.failure_detail)
    if not await asyncio.to_thread(_row_is_reusable, row):
        return IdentificationResolution(status="UNAVAILABLE", row=row, reason="UNAVAILABLE")
    return IdentificationResolution(status=SUCCEEDED, row=row)


@router.get("/resolve")
async def resolve_identification_result(
    image_id: int = Query(..., gt=0),
    model_id: int = Query(..., gt=0),
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    is_admin = current_user.is_admin
    try:
        resolution = await resolve_identification_for_change(
            db,
            user_id=current_user.id,
            image_id=image_id,
            model_id=model_id,
        )
    except TimeoutError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    if resolution.status == "MISSING":
        return api_response(200, "未找到匹配的识别结果", {"status": "MISSING"})
    if resolution.status == PROCESSING:
        return api_response(200, "识别结果处理中", {"status": PROCESSING})
    if resolution.status == "FAILED":
        return api_response(
            200,
            "识别结果失败",
            {"status": "FAILED", "failure_detail": resolution.reason},
        )
    if resolution.status == "UNAVAILABLE":
        return api_response(200, "识别结果文件不可用", {"status": "UNAVAILABLE"})
    return api_response(
        200,
        "查询成功",
        {"status": SUCCEEDED, "result": await _serialize_result_for_user(db, resolution.row, is_admin)},
    )

def _serialize_area(
    result_id,
    identity_sha256,
    status,
    values,
    completed_at,
    failure_detail=None,
):
    return {
        "result_id": result_id,
        "identity_sha256": identity_sha256,
        "area_status": status,
        "class_area_m2": values,
        "area_completed_at": _iso(completed_at),
        "area_failure_detail": failure_detail,
    }


@router.post("/{result_id}/areas")
async def calculate_identification_result_areas(
    result_id: str,
    identity_sha256: str = Query(
        ...,
        min_length=64,
        max_length=64,
        pattern=r"^[0-9a-f]{64}$",
    ),
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    user_id = current_user.id
    is_admin = current_user.is_admin
    row = await crud_results.get_result_by_id(db, result_id, user_id)
    if row is None:
        raise HTTPException(status_code=404, detail="识别结果不存在")
    if row.identity_sha256 != identity_sha256:
        raise HTTPException(status_code=409, detail="识别结果身份已更新，请重新查询")
    if row.status != SUCCEEDED:
        raise HTTPException(status_code=409, detail="识别结果尚不可用")
    if row.area_status == SUCCEEDED:
        areas = validate_class_area_m2(row.class_area_m2)
        return api_response(
            200,
            "面积汇总已存在",
            _serialize_area(
                row.id,
                identity_sha256,
                SUCCEEDED,
                areas,
                row.area_completed_at,
            ),
        )
    if (
        row.classes_path is None
        or row.valid_mask_path is None
        or row.completed_at is None
    ):
        raise HTTPException(status_code=409, detail="识别结果文件尚不可用")

    classes_path = row.classes_path
    valid_mask_path = row.valid_mask_path
    lease_owner = row.lease_owner
    generation_completed_at = row.completed_at
    await db.rollback()
    try:
        async with _classification_raster_semaphore:
            areas = await asyncio.to_thread(
                summarize_classification_area_m2,
                classes_path,
                valid_mask_path,
            )
    except TimeoutError as exc:
        logger.warning("面积统计等待超时 result=%s", result_id, exc_info=True)
        detail = str(exc) if is_admin else "面积统计暂时繁忙，请稍后重试"
        raise HTTPException(status_code=409, detail=detail) from exc
    except Exception as exc:
        logger.exception("面积统计失败 result=%s", result_id)
        area_completed_at = _utc_now()
        changed = await crud_results.mark_area_failed(
            db,
            result_id=result_id,
            user_id=user_id,
            lease_owner=lease_owner,
            completed_at=generation_completed_at,
            detail=str(exc),
            area_completed_at=area_completed_at,
        )
        if not changed:
            await db.rollback()
            raise HTTPException(status_code=409, detail="识别结果已更新，请重新查询") from exc
        await db.commit()
        detail = str(exc) if is_admin else "面积统计失败，请联系管理员"
        raise HTTPException(status_code=422, detail=detail) from exc

    area_completed_at = _utc_now()
    changed = await crud_results.mark_area_succeeded(
        db,
        result_id=result_id,
        user_id=user_id,
        lease_owner=lease_owner,
        completed_at=generation_completed_at,
        class_area_m2=areas,
        area_completed_at=area_completed_at,
    )
    if not changed:
        await db.rollback()
        raise HTTPException(status_code=409, detail="识别结果已更新，请重新查询")
    await db.commit()
    return api_response(
        200,
        "面积统计完成",
        _serialize_area(
            result_id,
            identity_sha256,
            SUCCEEDED,
            areas,
            area_completed_at,
        ),
    )


@router.get("/{result_id}")
async def get_identification_result(
    result_id: str,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
    runtime: InferenceRuntime = Depends(get_inference_runtime),
):
    is_admin = current_user.is_admin
    row = await crud_results.get_result_by_id(db, result_id, current_user.id)
    if row is None:
        raise HTTPException(status_code=404, detail="识别结果不存在")
    if row.status == SUCCEEDED and not await asyncio.to_thread(_row_is_reusable, row):
        await crud_results.invalidate_succeeded_result(db, row.id, current_user.id)
        await db.commit()
        row.status = "FAILED"
        row.failure_detail = "识别结果文件缺失或损坏"
    data = await _serialize_result_for_user(db, row, is_admin)
    if runtime.uses_model_registry:
        job = await db.scalar(select(InferenceJob).where(InferenceJob.result_id == row.id))
        if job is not None:
            data.update(task_status=job.status, failure=job.failure)
    return api_response(200, "查询成功", data)


@router.get("/{result_id}/render")
async def render_identification_result(
    result_id: str,
    bbox: str,
    width: int = Query(..., ge=1, le=4096),
    height: int = Query(..., ge=1, le=4096),
    srs: str = "EPSG:4326",
    classes: list[int] | None = Query(default=None),
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    selected = [1, 2, 3, 4, 5] if classes is None else list(dict.fromkeys(classes))
    invalid = [class_id for class_id in selected if class_id < 0 or class_id > 5]
    if invalid:
        raise HTTPException(status_code=422, detail="classes 中的类别 ID 必须在 0-5 之间")

    row = await crud_results.get_result_by_id(db, result_id, current_user.id)
    if row is None:
        raise HTTPException(status_code=404, detail="识别结果不存在")
    if row.status != SUCCEEDED:
        raise HTTPException(status_code=409, detail="识别结果尚不可用")
    try:
        def render_under_lock():
            with classification_result_lock(Path(row.classes_path).parent):
                return render_classification_png(
                    row.classes_path,
                    row.valid_mask_path,
                    bbox=bbox,
                    width=width,
                    height=height,
                    srs=srs,
                    classes=selected,
                )

        async with _classification_raster_semaphore:
            # Validation takes the same file lock as area scans; queue it too.
            if not await asyncio.to_thread(_row_is_reusable, row):
                raise HTTPException(status_code=409, detail="识别结果尚不可用")
            image = await asyncio.to_thread(render_under_lock)
    except TimeoutError as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc
    except (RenderBoundsError, ValueError) as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return Response(content=image, media_type="image/png")


@router.get("/{result_id}/vector", response_class=FileResponse)
async def download_identification_vector(
    result_id: str,
    format: VectorFormat,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
) -> FileResponse:
    row = await crud_results.get_succeeded_history_by_id(db, result_id, current_user.id)
    if row is None:
        raise HTTPException(status_code=404, detail="识别结果不存在或无权访问")
    missing_raster = "缺少原始结果栅格，无法导出矢量"
    if row.classes_path is None or row.valid_mask_path is None:
        raise HTTPException(status_code=409, detail=missing_raster)
    classes_path, valid_mask_path = Path(row.classes_path), Path(row.valid_mask_path)
    await db.rollback()

    def make_download() -> FileResponse:
        temporary = TemporaryDirectory(prefix="identification-vector-")
        try:
            path = export_identification_vector(classes_path, valid_mask_path, Path(temporary.name), format)
            return FileResponse(
                path,
                media_type="application/geopackage+sqlite3" if format == "gpkg" else "application/zip",
                filename=f"identification-{result_id}{path.suffix}",
                background=BackgroundTask(temporary.cleanup),
            )
        except Exception:
            temporary.cleanup()
            raise

    try:
        async with _classification_raster_semaphore:
            return await run_in_threadpool(make_download)
    except MissingIdentificationRasterError as exc:
        raise HTTPException(status_code=409, detail=missing_raster) from exc
    except TimeoutError as exc:
        raise HTTPException(status_code=409, detail="矢量导出暂时繁忙，请稍后重试") from exc
    except Exception as exc:
        logger.exception("识别矢量导出失败 result=%s", result_id)
        raise HTTPException(status_code=422, detail="矢量导出失败，请检查识别结果栅格") from exc


async def stop_generation_tasks() -> None:
    tasks = [
        task
        for result_tasks in _generation_tasks.values()
        for task in result_tasks
    ]
    for task in tasks:
        task.cancel()
    if tasks:
        await asyncio.gather(*tasks, return_exceptions=True)
