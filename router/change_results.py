import asyncio
import hashlib
import json
import logging
import os
import tempfile
import zipfile
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Annotated
from uuid import UUID, uuid4

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from fastapi.responses import FileResponse
from starlette.background import BackgroundTask
from starlette.concurrency import run_in_threadpool
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from crud import change_results as crud_results
from crud import images as crud_images
from crud import ml_models as crud_models
from services import change_orchestration
from services.change_orchestration import schedule_change_orchestration
from services.change_report import ReportError, build_change_report
from services.classification_change_vector_export import export_classification_change_vector
from services.history_deletion import (
    ComparisonDeletionPreview,
    HistoryDeletionConfirmation,
    confirm_history_deletion,
    preview_history_deletion,
)
from services.inference_runtime import get_inference_runtime
from utils.change_result_errors import (
    CHANGE_RESULT_NOT_RETRYABLE,
    INPUT_VERSION_UNAVAILABLE,
    REQUEST_ID_CONFLICT,
)
from utils.classification_contract import (
    CLASSIFICATION_SCHEME_VERSION,
    GRID_POLICY_VERSION as CLASSIFICATION_GRID_POLICY_VERSION,
    PIPELINE_VERSION,
    inference_parameters,
    ordered_class_definitions,
)
from utils.get_user_by_token import get_current_user
from utils.raster_vector_export import VectorFormat
from utils.response import api_response
from models.users import User
from utils.transition_matrix import (
    CALCULATION_VERSION as ANALYSIS_CALCULATION_VERSION,
    GRID_POLICY_VERSION as ANALYSIS_GRID_POLICY_VERSION,
)


router = APIRouter(prefix="/api/change-results", tags=["change-results"])
logger = logging.getLogger(__name__)
# GDAL polygonization can hold large allocations for each result.
_vector_export_semaphore = asyncio.Semaphore(1)


class CreateChangeResultRequest(BaseModel):
    request_id: UUID
    before_image_id: int = Field(..., gt=0)
    after_image_id: int = Field(..., gt=0)
    model_id: int = Field(..., gt=0)


class RetryChangeResultRequest(BaseModel):
    request_id: UUID


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value):
    return value.isoformat() if value is not None else None


def _canonical_sha256(payload: dict) -> str:
    canonical = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def _request_fingerprint(payload: CreateChangeResultRequest) -> str:
    return _canonical_sha256(
        {
            "before_image_id": payload.before_image_id,
            "after_image_id": payload.after_image_id,
            "model_id": payload.model_id,
        }
    )


def _source_descriptor(row, path_name: str, hash_prefix: str) -> dict:
    return {
        "name": row.image_name,
        "path": getattr(row, path_name),
        "cached_sha256": getattr(row, f"{hash_prefix}_sha256"),
        "cached_size": getattr(row, f"{hash_prefix}_sha256_size"),
        "cached_mtime_ns": getattr(row, f"{hash_prefix}_sha256_mtime_ns"),
    }


def _snapshot_resolution(value) -> str | None:
    if value is None:
        return None
    return format(Decimal(str(value)).quantize(Decimal("0.0001")), "f")


def _snapshot_metadata(row) -> dict:
    return {
        "name": row.image_name,
        "capture_date": row.capture_date.isoformat() if row.capture_date is not None else None,
        "satellite": row.satellite,
        "resolution": _snapshot_resolution(row.resolution),
    }


async def _submitted_inputs(
    db: AsyncSession,
    user_id: int,
    payload: CreateChangeResultRequest,
) -> dict:
    before = await crud_images.get_image_by_id(db, payload.before_image_id, user_id)
    after = await crud_images.get_image_by_id(db, payload.after_image_id, user_id)
    model = await crud_models.get_ml_model_by_id(db, payload.model_id, user_id)
    if before is None or after is None:
        raise HTTPException(status_code=404, detail="影像不存在")
    if model is None:
        raise HTTPException(status_code=404, detail="模型不存在")
    if model.model_type != "semantic_segmentation" or model.framework != "PyTorch":
        raise HTTPException(status_code=422, detail="模型不兼容")
    return {
        "before_image_id": before.id,
        "after_image_id": after.id,
        "model_id": model.id,
        "snapshot_metadata": {
            "before": _snapshot_metadata(before),
            "after": _snapshot_metadata(after),
            "model": {"name": model.model_name},
        },
        "before": _source_descriptor(before, "img_path", "content"),
        "after": _source_descriptor(after, "img_path", "content"),
        "model": {
            "name": model.model_name,
            "weight_path": model.weight_file_path,
            "cached_sha256": model.weight_content_sha256,
            "cached_size": model.weight_content_sha256_size,
            "cached_mtime_ns": model.weight_content_sha256_mtime_ns,
        },
        "identity_contract": {
            "inference_parameters": inference_parameters(),
            "classification_scheme_version": CLASSIFICATION_SCHEME_VERSION,
            "pipeline_version": PIPELINE_VERSION,
            "grid_policy_version": CLASSIFICATION_GRID_POLICY_VERSION,
        },
        "analysis_contract": {
            "calculation_version": ANALYSIS_CALCULATION_VERSION,
            "grid_policy_version": ANALYSIS_GRID_POLICY_VERSION,
        },
    }


async def _submitted_registry_inputs(
    db: AsyncSession, user_id: int, payload: CreateChangeResultRequest, runtime, *, version_id: int | None = None,
) -> dict:
    before = await crud_images.get_image_by_id(db, payload.before_image_id, user_id)
    after = await crud_images.get_image_by_id(db, payload.after_image_id, user_id)
    if before is None or after is None:
        raise HTTPException(404, "影像不存在")
    model, version = await runtime.resolve_model(db, payload.model_id, version_id=version_id)
    await crud_results.lock_classification_staging(db, user_id)
    before_result, _ = await runtime.stage(db, before, model, version, user_id)
    after_result, _ = await runtime.stage(db, after, model, version, user_id)
    return {
        "before_image_id": before.id,
        "after_image_id": after.id,
        "model_id": model.id,
        "snapshot_metadata": {"before": _snapshot_metadata(before), "after": _snapshot_metadata(after)},
        "before": {"result_id": before_result.id, "identity_sha256": before_result.identity_sha256},
        "after": {"result_id": after_result.id, "identity_sha256": after_result.identity_sha256},
        "model": {
            "id": model.id, "name": model.model_name,
            "version": version.version, "version_id": version.id,
        },
        "analysis_contract": {
            "calculation_version": ANALYSIS_CALCULATION_VERSION,
            "grid_policy_version": ANALYSIS_GRID_POLICY_VERSION,
        },
    }


def _preparation_key(user_id: int, submitted: dict) -> str:
    inputs = {
        key: value
        for key, value in submitted.items()
        if key != "snapshot_metadata"
    }
    return _canonical_sha256({"user_id": user_id, "inputs": inputs})


def _normalize_snapshot(snapshot):
    if not isinstance(snapshot, dict):
        return snapshot
    source = snapshot.get("source")
    if not isinstance(source, dict):
        return snapshot
    image = source.get("image")
    if not isinstance(image, dict):
        return snapshot
    normalized = dict(snapshot)
    normalized_source = dict(source)
    normalized_image = dict(image)
    fields = ("capture_date", "satellite", "resolution", "raster_resolution", "crs", "width", "height")
    for field in fields:
        normalized_image.setdefault(field, None)
    normalized_source["image"] = normalized_image
    normalized["source"] = normalized_source
    return normalized


def _period_status(row, period: str) -> dict:
    result_id = getattr(row, f"{period}_result_id")
    identity = getattr(row, f"{period}_identity_sha256")
    if result_id is not None:
        return {
            "status": "SUCCEEDED",
            "result_id": result_id,
            "identity_sha256": identity,
        }
    phase = row.phase
    if phase == f"ENSURING_{period.upper()}":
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


def _serialize(row, request_id: str) -> dict:
    model = row.submitted_inputs.get("model", {})
    data = {
        "result_id": row.id,
        "request_id": request_id,
        "status": row.status,
        "phase": row.phase,
        "inputs": {
            "before_image_id": row.before_image_id,
            "after_image_id": row.after_image_id,
            "model_id": model["id"] if "version_id" in model else row.source_model_id,
        },
        "periods": {
            "before": _period_status(row, "before"),
            "after": _period_status(row, "after"),
        },
        "started_at": _iso(row.started_at),
        "heartbeat_at": _iso(row.heartbeat_at),
        "completed_at": _iso(row.completed_at),
    }
    if row.status == crud_results.SUCCEEDED:
        transition = _serialize_transition(row)
        artifacts = _serialize_artifacts(row)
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
                    **(row.analysis_metadata or {}),
                },
                "calculated_at": _iso(row.calculated_at),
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
    elif row.status == crud_results.FAILED:
        data.update(
            {
                "error_code": row.error_code,
                "error_message": row.error_message,
                "error_data": row.error_data,
            }
        )
    return data


def _serialize_artifacts(row) -> dict | None:
    metadata = getattr(row, "artifact_metadata", None)
    if not isinstance(metadata, dict):
        return None
    result = {}
    for name, value in metadata.items():
        if name == "artifact_version" or not isinstance(value, dict):
            continue
        item = dict(value)
        filename = item.get("filename")
        if isinstance(filename, str):
            item["url"] = f"/api/change-results/{row.request_id}/artifacts/{filename}"
        result[name] = item
    return {"artifact_version": metadata.get("artifact_version"), **result}


def _artifact_root() -> Path:
    return Path(os.environ.get("CHANGE_RESULT_ARTIFACT_DIR", "uploads/change_result_artifacts"))


def _artifact_path(row, artifact_name: str) -> tuple[Path, str]:
    metadata = getattr(row, "artifact_metadata", None)
    if not isinstance(metadata, dict):
        raise HTTPException(status_code=404, detail="变化结果 artifact 不存在")
    item = next(
        (
            value
            for key, value in metadata.items()
            if key != "artifact_version"
            and isinstance(value, dict)
            and value.get("filename") == artifact_name
        ),
        None,
    )
    if item is None:
        raise HTTPException(status_code=404, detail="变化结果 artifact 不存在")
    root = _artifact_root().resolve()
    path = (root / str(row.id) / artifact_name).resolve()
    if path.parent != (root / str(row.id)).resolve() or not path.is_file():
        raise HTTPException(status_code=404, detail="变化结果 artifact 文件不存在")
    return path, item["media_type"]


_DOWNLOAD_ARTIFACTS = {
    "transition_geotiff",
    "visualization_png",
    "legend",
}
_DOWNLOAD_FILENAMES = {
    "transition_geotiff": "transition.tif",
    "visualization_png": "visualization.png",
    "legend": "legend.json",
}


def _download_artifact_paths(row) -> list[tuple[str, Path]]:
    """Resolve the persisted artifact set without deriving a new result."""
    metadata = getattr(row, "artifact_metadata", None)
    if not isinstance(metadata, dict) or metadata.get("artifact_version") is None:
        raise HTTPException(status_code=404, detail="该变化结果没有可下载的 artifact（legacy 结果）")
    root = _artifact_root().resolve()
    result_directory = (root / str(row.id)).resolve()
    if result_directory.parent != root:
        raise HTTPException(status_code=404, detail="变化结果 artifact 不存在")

    paths = []
    for key, item in metadata.items():
        if key == "artifact_version":
            continue
        if key not in _DOWNLOAD_ARTIFACTS or not isinstance(item, dict):
            continue
        filename = item.get("filename")
        if filename != _DOWNLOAD_FILENAMES[key] or Path(filename).name != filename:
            raise HTTPException(status_code=404, detail="变化结果 artifact 不存在")
        path = (result_directory / filename).resolve()
        if path.parent != result_directory or not path.is_file():
            raise HTTPException(status_code=404, detail="变化结果 artifact 文件不存在")
        paths.append((filename, path))

    if len(paths) != 3 or {filename for filename, _ in paths} != {
        "transition.tif",
        "visualization.png",
        "legend.json",
    }:
        raise HTTPException(status_code=404, detail="变化结果 artifact 不完整，无法下载")
    return paths


def _zip_download_response(row) -> FileResponse:
    paths = _download_artifact_paths(row)
    root = _artifact_root().resolve()
    root.mkdir(parents=True, exist_ok=True)
    file_descriptor, archive_name = tempfile.mkstemp(
        prefix=f".change-result-{row.id}-",
        suffix=".zip",
        dir=root,
    )
    os.close(file_descriptor)
    try:
        with zipfile.ZipFile(archive_name, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for filename, path in paths:
                archive.write(path, arcname=filename)
    except BaseException:
        try:
            os.unlink(archive_name)
        except FileNotFoundError:
            pass
        raise

    return FileResponse(
        archive_name,
        media_type="application/zip",
        filename=f"change-result-{row.id}.zip",
        headers={"Cache-Control": "no-store"},
        background=BackgroundTask(_remove_download_archive, archive_name),
    )


def _remove_download_archive(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


def _history_result_status(row) -> str:
    if row.matrix_m2 is None or row.calculated_at is None:
        return "INCOMPLETE"
    return "AVAILABLE"


def _serialize_history_item(row, model_available: bool) -> dict:
    return {
        "result_id": row.id,
        "request_id": row.request_id,
        "completed_at": _iso(row.completed_at),
        "calculated_at": _iso(row.calculated_at),
        "result_status": _history_result_status(row),
        "model_available": model_available,
        "before": _normalize_snapshot(row.before_snapshot),
        "after": _normalize_snapshot(row.after_snapshot),
    }


@router.get("/history")
async def list_change_history(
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
    model_availability = await crud_results.get_history_model_availability(db, rows)
    return api_response(
        200,
        "查询成功",
        {
            "items": [_serialize_history_item(row, model_availability[row.id]) for row in rows],
            "total": total,
            "page": page,
            "page_size": page_size,
        },
    )


def _history_image_summary(snapshot: dict | None) -> dict:
    source = {} if snapshot is None else snapshot
    return {"name": source.get("name"), "capture_date": source.get("capture_date")}


@router.get("/history/unified")
async def list_unified_history(
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
    mode: crud_results.HistoryMode | None = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=100)] = 20,
):
    rows, total = await crud_results.list_unified_history(
        db, current_user.id, mode=mode, offset=(page - 1) * page_size, limit=page_size,
    )
    return api_response(200, "查询成功", {
        "items": [{
            "mode": row.mode,
            "result_id": row.classification_id if row.mode == "classification" else row.binary_id,
            "completed_at": _iso(row.completed_at),
            "result_status": "AVAILABLE" if row.available else "INCOMPLETE",
            "model_available": row.model_available,
            "source": {
                "before": _history_image_summary(row.before),
                "after": _history_image_summary(row.after),
                "model": {"name": row.model_name},
            },
        } for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    })


@router.post("/history/delete-preview")
async def preview_comparison_history_deletion(
    payload: ComparisonDeletionPreview,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    data = await preview_history_deletion(db, current_user.id, "classification", payload.result_ids)
    return api_response(200, "删除预览成功", data)


@router.post("/history/delete-confirm")
async def delete_comparison_history(
    payload: HistoryDeletionConfirmation,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
):
    data = await confirm_history_deletion(
        db, current_user.id, "classification", payload.confirmation_token,
        (_artifact_root(), change_orchestration.SNAPSHOT_ROOT),
    )
    return api_response(200, "删除已处理", data)


@router.get("/history/{result_id}/report.pdf")
async def get_change_history_report(
    result_id: int,
    unit: str = Query("ha"),
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    try:
        content = await build_change_report(db, result_id, current_user.id, unit)
    except ReportError as exc:
        return api_response(exc.status, exc.message, {"missing_items": exc.missing_items})
    return Response(content=content, media_type="application/pdf", headers={"Cache-Control": "no-store"})


@router.get("/history/{result_id}")
async def get_change_history(
    result_id: int,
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
    if _history_result_status(row) == "INCOMPLETE":
        return api_response(
            409,
            "变化历史结果数据不完整",
            {"result_id": result_id, "status": "INCOMPLETE"},
        )
    data = _serialize(row, row.request_id)
    model_availability = await crud_results.get_history_model_availability(db, [row])
    data["model_available"] = model_availability[row.id]
    return api_response(200, "查询成功", data)


@router.get("/history/{result_id}/artifacts/{artifact_name}")
async def get_change_history_artifact(
    result_id: int,
    artifact_name: str,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    row = await crud_results.get_succeeded_history_by_id(db, result_id, current_user.id)
    if row is None or _history_result_status(row) == "INCOMPLETE":
        raise HTTPException(status_code=404, detail="历史记录不存在或无权访问")
    path, media_type = _artifact_path(row, artifact_name)
    return FileResponse(path, media_type=media_type, filename=artifact_name)


@router.get("/history/{result_id}/download.zip")
async def download_change_history_artifacts(
    result_id: int,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    row = await crud_results.get_succeeded_history_by_id(db, result_id, current_user.id)
    if row is None or _history_result_status(row) == "INCOMPLETE":
        raise HTTPException(status_code=404, detail="历史记录不存在或无权访问")
    return _zip_download_response(row)


@router.get("/history/{result_id}/vector", response_class=FileResponse)
async def download_classification_change_vector(
    result_id: int,
    format: VectorFormat,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> FileResponse:
    row = await crud_results.get_succeeded_history_by_id(db, result_id, current_user.id)
    if row is None:
        raise HTTPException(status_code=404, detail="变化结果不存在或无权访问")

    missing_raster = "缺少原始结果栅格，无法导出矢量"
    metadata = row.artifact_metadata
    item = metadata.get("transition_geotiff") if isinstance(metadata, dict) else None
    filename = _DOWNLOAD_FILENAMES["transition_geotiff"]
    if not isinstance(item, dict) or item.get("filename") != filename:
        raise HTTPException(status_code=409, detail=missing_raster)
    await db.rollback()

    def make_download() -> FileResponse:
        root = _artifact_root().resolve()
        directory = (root / str(result_id)).resolve()
        raster_path = (directory / filename).resolve()
        if directory.parent != root or raster_path.parent != directory or not raster_path.is_file():
            raise HTTPException(status_code=409, detail=missing_raster)

        temporary = tempfile.TemporaryDirectory(prefix="classification-change-vector-")
        try:
            path = export_classification_change_vector(raster_path, Path(temporary.name), format)
            return FileResponse(
                path,
                media_type="application/geopackage+sqlite3" if format == "gpkg" else "application/zip",
                filename=f"classification-change-{result_id}{path.suffix}",
                headers={"Cache-Control": "no-store"},
                background=BackgroundTask(temporary.cleanup),
            )
        except Exception:
            temporary.cleanup()
            raise

    try:
        async with _vector_export_semaphore:
            return await run_in_threadpool(make_download)
    except HTTPException:
        raise
    except Exception as exc:
        logger.exception("分类对比矢量导出失败 result=%s", result_id)
        raise HTTPException(status_code=422, detail="矢量导出失败，请检查原始转移栅格") from exc


def _failure(row, request_id: str):
    details = dict(row.error_data or {})
    details.update(
        {
            "request_id": request_id,
            "status": row.status,
            "phase": row.phase,
            "error_code": row.error_code,
        }
    )
    return api_response(row.error_http_status, row.error_message, details)


def _response(row, request_id: str):
    if row.status == crud_results.PROCESSING:
        return api_response(202, "变化分析处理中", _serialize(row, request_id))
    if row.status == crud_results.FAILED:
        return _failure(row, request_id)
    return api_response(200, "变化分析完成", _serialize(row, request_id))


async def _claim(
    db: AsyncSession,
    *,
    request_id: str,
    request_fingerprint: str,
    submitted: dict,
    user_id: int,
    retry_of_request_id: str | None = None,
    before_result_id: str | None = None,
    before_identity_sha256: str | None = None,
    after_result_id: str | None = None,
    after_identity_sha256: str | None = None,
):
    owner = f"{uuid4().hex}"
    try:
        claim = await crud_results.claim_submission(
            db,
            request_id=request_id,
            request_fingerprint=request_fingerprint,
            preparation_key=_preparation_key(user_id, submitted),
            submitted_inputs=submitted,
            user_id=user_id,
            owner=owner,
            now=_now(),
            retry_of_request_id=retry_of_request_id,
            before_result_id=before_result_id,
            before_identity_sha256=before_identity_sha256,
            after_result_id=after_result_id,
            after_identity_sha256=after_identity_sha256,
        )
    except crud_results.ClassificationSourceUnavailable as exc:
        await db.rollback()
        return api_response(409, str(exc), {"request_id": request_id, "error_code": INPUT_VERSION_UNAVAILABLE})
    if claim.request_conflict:
        await db.rollback()
        return api_response(
            409,
            "request_id 已用于另一组变化分析输入",
            {"request_id": request_id, "error_code": REQUEST_ID_CONFLICT},
        )
    await db.commit()
    if claim.should_start:
        schedule_change_orchestration(
            claim.row.id,
            user_id,
            claim.row.lease_owner,
        )
    return api_response(202, "变化分析任务已接收", _serialize(claim.row, request_id))


def require_change_creation(runtime=Depends(get_inference_runtime)):
    runtime.ensure_available()
    return runtime


@router.post("")
async def create_change_result(
    payload: CreateChangeResultRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
    runtime=Depends(require_change_creation),
):
    user_id = current_user.id
    request_id = str(payload.request_id)
    fingerprint = _request_fingerprint(payload)
    binding = await crud_results.get_request_binding(db, request_id, user_id)
    if binding is not None:
        if binding.request_fingerprint == fingerprint:
            row = await crud_results.get_by_id(db, binding.change_result_id)
        elif binding.request_fingerprint.startswith("legacy:"):
            row = await crud_results.get_by_id(db, binding.change_result_id)
            matching_inputs = (
                row.before_image_id == payload.before_image_id
                and row.after_image_id == payload.after_image_id
                and row.source_model_id == payload.model_id
            )
            if not matching_inputs:
                return api_response(
                    409,
                    "request_id 已用于另一组变化分析输入",
                    {"request_id": request_id, "error_code": REQUEST_ID_CONFLICT},
                )
            binding.request_fingerprint = fingerprint
            await db.commit()
        else:
            return api_response(
                409,
                "request_id 已用于另一组变化分析输入",
                {"request_id": request_id, "error_code": REQUEST_ID_CONFLICT},
            )
        return api_response(202, "变化分析任务已接收", _serialize(row, request_id))
    if payload.before_image_id == payload.after_image_id:
        raise HTTPException(422, "请选择两条不同的影像记录")
    submitted = (
        await _submitted_registry_inputs(db, user_id, payload, runtime)
        if runtime is not None and runtime.uses_model_registry
        else await _submitted_inputs(db, user_id, payload)
    )
    return await _claim(
        db,
        request_id=request_id,
        request_fingerprint=fingerprint,
        submitted=submitted,
        user_id=user_id,
    )


@router.post("/{request_id}/retry")
async def retry_change_result(
    request_id: UUID,
    payload: RetryChangeResultRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
    runtime=Depends(require_change_creation),
):
    user_id = current_user.id
    original_request_id = str(request_id)
    new_request_id = str(payload.request_id)
    if new_request_id == original_request_id:
        return api_response(
            409,
            "重试必须使用新的 request_id",
            {"request_id": original_request_id, "error_code": REQUEST_ID_CONFLICT},
        )
    await crud_results.expire_request(
        db,
        request_id=original_request_id,
        user_id=user_id,
        now=_now(),
    )
    await db.commit()
    row = await crud_results.get_by_request(db, original_request_id, user_id)
    if row is None:
        raise HTTPException(status_code=404, detail="变化分析结果不存在")
    if row.status != crud_results.FAILED:
        return api_response(
            409,
            "只有失败的变化分析可以重试",
            {
                "request_id": original_request_id,
                "error_code": CHANGE_RESULT_NOT_RETRYABLE,
            },
        )
    submitted = dict(row.submitted_inputs)
    if "before" not in submitted or "after" not in submitted or "model" not in submitted:
        return api_response(
            409,
            "原任务没有可重试的冻结输入描述",
            {
                "request_id": original_request_id,
                "error_code": CHANGE_RESULT_NOT_RETRYABLE,
            },
        )
    retry_payload = CreateChangeResultRequest(
        request_id=payload.request_id,
        before_image_id=submitted["before_image_id"],
        after_image_id=submitted["after_image_id"],
        model_id=submitted["model_id"],
    )
    if runtime is not None and runtime.uses_model_registry:
        model = submitted["model"]
        if "version_id" not in model:
            raise HTTPException(409, "原任务所用模型版本已不可用，请重新提交")
        restaged = await _submitted_registry_inputs(db, user_id, retry_payload, runtime, version_id=model["version_id"])
        if any(restaged[period]["identity_sha256"] != submitted[period]["identity_sha256"]
               for period in ("before", "after")):
            raise HTTPException(409, "原任务的影像内容已变化，请重新提交")
        submitted = {**submitted, "before": restaged["before"], "after": restaged["after"]}
    return await _claim(
        db,
        request_id=new_request_id,
        request_fingerprint=_request_fingerprint(retry_payload),
        submitted=submitted,
        user_id=user_id,
        retry_of_request_id=original_request_id,
        before_result_id=row.before_result_id,
        before_identity_sha256=row.before_identity_sha256,
        after_result_id=row.after_result_id,
        after_identity_sha256=row.after_identity_sha256,
    )


@router.get("/{request_id}")
async def get_change_result(
    request_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    value = str(request_id)
    await crud_results.expire_request(
        db,
        request_id=value,
        user_id=current_user.id,
        now=_now(),
    )
    await db.commit()
    row = await crud_results.get_by_request(db, value, current_user.id)
    if row is None:
        raise HTTPException(status_code=404, detail="变化分析结果不存在")
    return _response(row, value)


@router.get("/{request_id}/artifacts/{artifact_name}")
async def get_change_result_artifact(
    request_id: UUID,
    artifact_name: str,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    value = str(request_id)
    row = await crud_results.get_by_request(db, value, current_user.id)
    if row is None or row.status != crud_results.SUCCEEDED:
        raise HTTPException(status_code=404, detail="变化结果不存在或尚未完成")
    path, media_type = _artifact_path(row, artifact_name)
    return FileResponse(path, media_type=media_type, filename=artifact_name)


@router.get("/{request_id}/download.zip")
async def download_change_result_artifacts(
    request_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    row = await crud_results.get_by_request(db, str(request_id), current_user.id)
    if row is None or row.status != crud_results.SUCCEEDED:
        raise HTTPException(status_code=404, detail="变化结果不存在或尚未完成")
    return _zip_download_response(row)


@router.get("/{request_id}/artifacts")
async def get_change_result_artifacts(
    request_id: UUID,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    value = str(request_id)
    row = await crud_results.get_by_request(db, value, current_user.id)
    if row is None:
        raise HTTPException(status_code=404, detail="变化结果不存在")
    if row.status != crud_results.SUCCEEDED:
        return api_response(409, "变化结果尚未完成", {"status": row.status})
    return api_response(200, "查询成功", _serialize_artifacts(row))
