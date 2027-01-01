"""Access rules for products derived from a saved classification comparison."""

from pathlib import Path
from typing import Literal

from PIL import Image
from rasterio.errors import RasterioError
from sqlalchemy.ext.asyncio import AsyncSession

from models.change_results import ChangeResult
from schemas.change.status import MappingStatus
from services.change.artifacts import (
    ARTIFACT_FILES,
    ARTIFACT_VERSION,
    NODATA_VALUE,
    VERIFICATION_VERSION,
    open_transition_raster,
    read_artifact_legend,
    read_artifact_visualization,
    resolve_saved_artifact,
)
from services.change.errors import ChangeResultError
from services.change.mapping import mapping_status
from services.change.transition_matrix import CLASS_COUNT
from services.exports.sources import fingerprint
from utils.content_hash import resolve_stable_content_sha256
from utils.gis.classification_storage import RasterGrid


def artifact_source_key(row: ChangeResult) -> str:
    calculated_at = row.calculated_at
    return fingerprint(row.analysis_identity_sha256, row.artifact_metadata,
                       calculated_at.isoformat() if calculated_at else None,
                       row.crs, row.transform, row.raster_width, row.raster_height)


def needs_legacy_artifact_verification(row: ChangeResult) -> bool:
    metadata = row.artifact_metadata
    if not isinstance(metadata, dict) or metadata.get("verification_version") == VERIFICATION_VERSION:
        return False
    if not all(
        isinstance(metadata.get(kind), dict) and metadata[kind].get("filename") == filename
        for kind, (filename, _) in ARTIFACT_FILES.items()
    ):
        return False
    version = metadata.get("artifact_version")
    return version is None or (
        version == ARTIFACT_VERSION and bool(getattr(row, "analysis_identity_sha256", None))
        and all(isinstance(snapshot, dict) and snapshot.get("completed_at") and snapshot.get("identity_sha256")
                for snapshot in (row.before_snapshot, row.after_snapshot))
    )


async def verify_legacy_artifact_metadata(db: AsyncSession, row: ChangeResult) -> dict | None:
    if needs_legacy_artifact_verification(row):
        from services.change.mapping_execution import verify_legacy_mapping

        return await verify_legacy_mapping(db, row)
    return row.artifact_metadata


def check_mapping_access(row: ChangeResult, purpose: Literal["report", "vector", "zip"]) -> MappingStatus:
    status = mapping_status(row)
    product = {"report": "报告", "vector": "矢量", "zip": "ZIP"}[purpose]
    if status in ("NOT_STARTED", "RUNNING", "RECOVERY_PENDING", "STOPPING"):
        raise ChangeResultError(409, f"变化图还在处理或核对中，请等制图完成后再生成{product}。", {
            "error_code": "CHANGE_MAPPING_PENDING", "mapping_status": status, "actions": ["check_result"],
        })
    if purpose == "report" and status in ("FAILED", "STOPPED"):
        raise ChangeResultError(409, "变化图尚未生成，需补齐变化图后才能生成报告。", {
            "error_code": "CHANGE_MAPPING_REQUIRED", "mapping_status": status, "actions": ["check_result"],
        })
    if purpose == "vector" and status in ("FAILED", "STOPPED"):
        try:
            resolve_saved_artifact(row.id, row.artifact_metadata, "transition_geotiff")
        except (ChangeResultError, OSError) as exc:
            raise ChangeResultError(409, "缺少可用的转移栅格，无法生成矢量。", {
                "error_code": "CHANGE_MAPPING_RASTER_REQUIRED", "mapping_status": status,
                "actions": ["check_result"],
            }) from exc
    if purpose == "report" and status == "UNVERIFIED" and not needs_legacy_artifact_verification(row):
        raise ChangeResultError(409, "暂时无法确认这条历史的变化图来源，核实后才能生成报告。", {
            "error_code": "CHANGE_MAPPING_UNVERIFIED", "mapping_status": status, "actions": ["check_result"],
        })
    return status


def readable_artifact_path(
    result_id: int, metadata: dict | None, kind: str, grid: RasterGrid | None, *,
    verify_all: bool = False, allow_legacy_diagonal: bool = False, scan_transition_pixels: bool = True,
) -> Path:
    """Resolve and read the saved product, preserving missing and unreadable meanings."""
    try:
        path = resolve_saved_artifact(result_id, metadata, kind)
        item = metadata[kind]
        saved_digest = item.get("sha256")
        if saved_digest is not None:
            info = path.stat()
            if verify_all or info.st_size != item.get("size_bytes") or info.st_mtime_ns != item.get("mtime_ns"):
                digest, _ = resolve_stable_content_sha256(path)
                if digest != saved_digest:
                    raise ValueError("成果文件与已保存的校验信息不一致")
        if kind == "transition_geotiff":
            with open_transition_raster(path, grid) as raster:
                if verify_all and scan_transition_pixels:
                    for _, window in raster.block_windows(1):
                        pixels = raster.read(1, window=window)
                        invalid = pixels >= CLASS_COUNT**2
                        if saved_digest is not None or not allow_legacy_diagonal:
                            invalid |= pixels // CLASS_COUNT == pixels % CLASS_COUNT
                        if ((pixels != NODATA_VALUE) & invalid).any():
                            raise ValueError("转移栅格包含无效转移编码")
                else:
                    height, width = raster.block_shapes[0]
                    last_block = raster.block_window(1, (raster.height - 1) // height, (raster.width - 1) // width)
                    raster.read(1, window=last_block)
        elif kind == "visualization_png":
            read_artifact_visualization(path).close()
        else:
            read_artifact_legend(path)
    except (OSError, RasterioError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ChangeResultError(404, "系统无法读取已保存的成果文件，请稍后核对结果。", {
            "error_code": "ARTIFACT_UNAVAILABLE", "status": "SUCCEEDED", "result_id": result_id,
            "missing_items": [ARTIFACT_FILES[kind][0]], "actions": ["check_result"],
            "artifact_status": "UNREADABLE",
        }) from exc
    return path
