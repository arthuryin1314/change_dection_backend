import asyncio
from typing import cast
from uuid import UUID

from models.change_results import ChangeResult, has_saved_matrix
from schemas.change.status import ACTIVE_MAPPING_STATES, MappingStatus, SUCCEEDED
from services.change.artifacts import ARTIFACT_VERSION
from services.resource.heavy_tasks import heavy_tasks


def mapping_status(row: ChangeResult) -> MappingStatus:
    stored = getattr(row, "mapping_status", None)
    if stored is not None:
        return cast(MappingStatus, stored)
    if row.status != SUCCEEDED:
        return "NOT_STARTED"
    metadata = getattr(row, "artifact_metadata", None)
    if isinstance(metadata, dict) and metadata.get("artifact_version") == ARTIFACT_VERSION:
        return "SUCCEEDED"
    return "UNVERIFIED"


def matrix_ready(row: ChangeResult) -> bool:
    return has_saved_matrix(row) or (
        row.status == SUCCEEDED and row.matrix_m2 is not None and row.calculated_at is not None
    )


def mapping_attempt_id(row: ChangeResult) -> UUID | None:
    stored = getattr(row, "mapping_attempt_id", None)
    if stored is not None:
        return stored
    if has_saved_matrix(row):
        return UUID(row.request_id)
    return None


def mapping_actions(row: ChangeResult) -> dict:
    status = mapping_status(row)
    attempt = mapping_attempt_id(row)
    stage = None
    stop_requested_at = getattr(row, "mapping_stop_requested_at", None)
    stop_confirmed_at = row.heartbeat_at if status == "STOPPED" and stop_requested_at is not None else None
    if status in ACTIVE_MAPPING_STATES and attempt is not None:
        resource = heavy_tasks.status(row.user_id, attempt)
        if resource is not None:
            stage = "QUEUED" if resource.state == "waiting" else "GENERATING"
        elif status == "RECOVERY_PENDING":
            stage = "VERIFYING"
    return {
        "mapping_status": status,
        "mapping_attempt_id": str(attempt) if attempt is not None else None,
        "mapping_can_stop": status in ("RUNNING", "RECOVERY_PENDING"),
        "mapping_can_regenerate": status in ("FAILED", "STOPPED"),
        "mapping_stage": stage,
        "mapping_message": getattr(row, "mapping_message", None),
        "mapping_stop_requested_at": stop_requested_at.isoformat() if stop_requested_at is not None else None,
        "mapping_stop_confirmed_at": stop_confirmed_at.isoformat() if stop_confirmed_at is not None else None,
    }


async def mapping_details(row: ChangeResult) -> dict:
    data = mapping_actions(row)
    metadata = getattr(row, "artifact_metadata", None)
    if not isinstance(metadata, dict):
        if data["mapping_status"] == "UNVERIFIED" and getattr(row, "analysis_identity_sha256", None):
            data["mapping_message"] = "原转移图来源尚未核实，可尝试用原统计和原识别结果重新生成。"
            data["mapping_can_regenerate"] = True
        return data

    from services.change.artifacts import inspect_artifact_files

    files = await asyncio.to_thread(inspect_artifact_files, row.id, metadata)
    data["mapping_files"] = files
    missing = [name for name, state in files.items() if state in ("MISSING", "CHANGED")]
    if data["mapping_status"] in ("SUCCEEDED", "UNVERIFIED"):
        if missing:
            data["mapping_can_regenerate"] = True
            data["mapping_message"] = f"转移图文件缺失或已损坏：{'、'.join(missing)}。"
            data["mapping_status"] = "FAILED"
        elif data["mapping_status"] == "UNVERIFIED" or "UNREADABLE" in files.values():
            data["mapping_message"] = "转移图文件暂待核实。"
            data["mapping_can_regenerate"] = bool(getattr(row, "analysis_identity_sha256", None))
            data["mapping_status"] = "UNVERIFIED"
    return data
