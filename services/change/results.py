from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from crud.change import results as crud_results
from models.change_results import ChangeResult
from schemas.change.status import FAILED, SUCCEEDED
from services.change.errors import ChangeResultError
from utils.classification_contract import ordered_class_definitions


def format_timestamp(value):
    return value.isoformat() if value is not None else None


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


def serialize_result(row, request_id: str) -> dict:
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
        "started_at": format_timestamp(row.started_at),
        "heartbeat_at": format_timestamp(row.heartbeat_at),
        "completed_at": format_timestamp(row.completed_at),
    }
    if row.status == SUCCEEDED:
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
                    **(row.analysis_metadata or {}),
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
    elif row.status == FAILED:
        data.update(
            {
                "error_code": row.error_code,
                "error_message": row.error_message,
                "error_data": row.error_data,
            }
        )
    return data


def serialize_artifacts(row) -> dict | None:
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


def _history_result_status(row) -> str:
    if row.matrix_m2 is None or row.calculated_at is None:
        return "INCOMPLETE"
    return "AVAILABLE"


def _serialize_history_item(row, model_available: bool) -> dict:
    return {
        "result_id": row.id,
        "request_id": row.request_id,
        "completed_at": format_timestamp(row.completed_at),
        "calculated_at": format_timestamp(row.calculated_at),
        "result_status": _history_result_status(row),
        "model_available": model_available,
        "before": _normalize_snapshot(row.before_snapshot),
        "after": _normalize_snapshot(row.after_snapshot),
    }


async def get_current_result(db: AsyncSession, request_id: str, user_id: int):
    await crud_results.expire_request(
        db,
        request_id=request_id,
        user_id=user_id,
        now=datetime.now(timezone.utc),
    )
    await db.commit()
    row = await crud_results.get_by_request(db, request_id, user_id)
    if row is None:
        raise ChangeResultError(404, "变化分析结果不存在")
    return row


async def list_history(db: AsyncSession, user_id: int, page: int, page_size: int) -> dict:
    rows, total = await crud_results.list_succeeded_history(
        db,
        user_id,
        offset=(page - 1) * page_size,
        limit=page_size,
    )
    model_availability = await crud_results.get_history_model_availability(db, rows)
    return {
        "items": [_serialize_history_item(row, model_availability[row.id]) for row in rows],
        "total": total,
        "page": page,
        "page_size": page_size,
    }


async def get_history(db: AsyncSession, result_id: int, user_id: int) -> dict:
    row = await crud_results.get_succeeded_history_by_id(db, result_id, user_id)
    if row is None:
        raise ChangeResultError(404, "历史记录不存在或无权访问")
    if _history_result_status(row) == "INCOMPLETE":
        raise ChangeResultError(
            409,
            "变化历史结果数据不完整",
            {"result_id": result_id, "status": "INCOMPLETE"},
        )
    data = serialize_result(row, row.request_id)
    model_availability = await crud_results.get_history_model_availability(db, [row])
    data["model_available"] = model_availability[row.id]
    return data


async def get_downloadable_history(db: AsyncSession, result_id: int, user_id: int) -> ChangeResult:
    row = await crud_results.get_succeeded_history_by_id(db, result_id, user_id)
    if row is None or _history_result_status(row) == "INCOMPLETE":
        raise ChangeResultError(404, "历史记录不存在或无权访问")
    return row


async def get_downloadable_result(db: AsyncSession, request_id: str, user_id: int) -> ChangeResult:
    row = await crud_results.get_by_request(db, request_id, user_id)
    if row is None or row.status != SUCCEEDED:
        raise ChangeResultError(404, "变化结果不存在或尚未完成")
    return row


async def get_artifact_metadata(db: AsyncSession, request_id: str, user_id: int) -> dict | None:
    row = await crud_results.get_by_request(db, request_id, user_id)
    if row is None:
        raise ChangeResultError(404, "变化结果不存在")
    if row.status != SUCCEEDED:
        raise ChangeResultError(409, "变化结果尚未完成", {"status": row.status})
    return serialize_artifacts(row)
