"""Access rules for products derived from a saved classification comparison."""

from pathlib import Path
from typing import Literal

from PIL import Image
from rasterio.errors import RasterioError

from models.change_results import ChangeResult
from schemas.change.status import MappingStatus
from services.change.artifacts import (
    ARTIFACT_FILES,
    NODATA_VALUE,
    open_transition_raster,
    read_artifact_legend,
    read_artifact_visualization,
    resolve_saved_artifact,
)
from services.change.errors import ChangeResultError
from services.change.mapping import mapping_status
from services.change.transition_matrix import CLASS_COUNT
from utils.gis.classification_storage import RasterGrid


def check_mapping_access(row: ChangeResult, purpose: Literal["report", "vector", "zip"]) -> MappingStatus:
    status = mapping_status(row)
    product = {"report": "报告", "vector": "矢量", "zip": "ZIP"}[purpose]
    if status in ("NOT_STARTED", "RUNNING", "RECOVERY_PENDING"):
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
    if purpose == "report" and status == "UNVERIFIED":
        raise ChangeResultError(409, "暂时无法确认这条历史的变化图来源，核实后才能生成报告。", {
            "error_code": "CHANGE_MAPPING_UNVERIFIED", "mapping_status": status, "actions": ["check_result"],
        })
    return status


def readable_artifact_path(
    result_id: int, metadata: dict | None, kind: str, grid: RasterGrid | None, *, verify_all: bool = False,
) -> Path:
    """Resolve and read the saved product, preserving missing and unreadable meanings."""
    try:
        path = resolve_saved_artifact(result_id, metadata, kind)
        if kind == "transition_geotiff":
            with open_transition_raster(path, grid) as raster:
                if verify_all:
                    for _, window in raster.block_windows(1):
                        pixels = raster.read(1, window=window)
                        invalid = (pixels >= CLASS_COUNT**2) | (pixels // CLASS_COUNT == pixels % CLASS_COUNT)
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
