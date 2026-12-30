import asyncio
import os
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from anyio import CancelScope
from PIL import Image
from rasterio.errors import RasterioError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from schemas.change.status import SUCCEEDED
from services.change.artifacts import (
    ARTIFACT_FILES,
    open_transition_raster,
    read_artifact_legend,
    read_artifact_visualization,
    resolve_saved_artifact,
)
from services.change.errors import ChangeResultError
from services.change.storage import artifact_root
from utils.gis.classification_storage import RasterGrid, saved_raster_grid


@dataclass(frozen=True)
class GeneratedDownload:
    path: Path
    media_type: str
    filename: str
    cleanup: Callable[[], None]


def _validated_artifact_path(
    result_id: int, metadata: dict | None, kind: str, grid: RasterGrid | None,
) -> Path:
    path = resolve_saved_artifact(result_id, metadata, kind)
    try:
        if kind == "transition_geotiff":
            with open_transition_raster(path, grid) as raster:
                height, width = raster.block_shapes[0]
                last_block = raster.block_window(1, (raster.height - 1) // height, (raster.width - 1) // width)
                raster.read(1, window=last_block)
        elif kind == "visualization_png":
            read_artifact_visualization(path).close()
        else:
            read_artifact_legend(path)
    except (OSError, RasterioError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ChangeResultError(404, "系统无法读取已保存的成果文件，请联系开发人员", {
            "error_code": "ARTIFACT_UNAVAILABLE", "status": SUCCEEDED, "result_id": result_id,
            "missing_items": [ARTIFACT_FILES[kind][0]], "actions": ["check_result"],
        }) from exc
    return path


def artifact_path(row, artifact_name: str) -> tuple[Path, str]:
    for kind, (filename, media_type) in ARTIFACT_FILES.items():
        if filename == artifact_name:
            grid = saved_raster_grid(row) if kind == "transition_geotiff" else None
            return _validated_artifact_path(row.id, row.artifact_metadata, kind, grid), media_type
    raise ChangeResultError(404, "找不到所选成果，请返回任务结果查看可用文件")


async def create_zip(db: AsyncSession, row) -> GeneratedDownload:
    metadata = row.artifact_metadata
    if not isinstance(metadata, dict) or metadata.get("artifact_version") is None:
        raise ChangeResultError(404, "这条历史记录未保存可下载的文件，仍可查看已有结果")
    if not ARTIFACT_FILES.keys() <= metadata.keys():
        missing = [filename for kind, (filename, _) in ARTIFACT_FILES.items() if kind not in metadata]
        raise ChangeResultError(404, "这条记录缺少部分结果文件，无法下载完整的 ZIP。请尝试单独下载需要的文件。", {
            "error_code": "ARTIFACT_UNAVAILABLE", "status": SUCCEEDED, "result_id": row.id,
            "missing_items": missing, "actions": ["check_result"],
        })
    result_id = row.id
    grid = saved_raster_grid(row)
    await db.rollback()
    compression = asyncio.create_task(run_in_threadpool(_write_zip, result_id, metadata, grid))
    try:
        return await asyncio.shield(compression)
    except asyncio.CancelledError:
        # The thread can finish writing after cancellation. Reclaim the ZIP before exiting.
        with CancelScope(shield=True):
            (abandoned,) = await asyncio.gather(compression, return_exceptions=True)
            if isinstance(abandoned, GeneratedDownload):
                await run_in_threadpool(abandoned.cleanup)
        raise
    except OSError as exc:
        raise ChangeResultError(500, "变化结果 ZIP 打包失败", {
            "status": SUCCEEDED, "result_id": result_id, "actions": ["check_result"],
            "reason_code": "CHANGE_ZIP_INTERNAL_ERROR",
        }) from exc


def _write_zip(result_id: int, metadata: dict, grid: RasterGrid | None) -> GeneratedDownload:
    paths = [
        (filename, _validated_artifact_path(result_id, metadata, kind, grid))
        for kind, (filename, _) in ARTIFACT_FILES.items()
    ]
    root = artifact_root().resolve()
    root.mkdir(parents=True, exist_ok=True)
    file_descriptor, archive_name = tempfile.mkstemp(
        prefix=f".change-result-{result_id}-",
        suffix=".zip",
        dir=root,
    )
    try:
        os.close(file_descriptor)
        with zipfile.ZipFile(archive_name, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for filename, path in paths:
                archive.write(path, arcname=filename)
    except BaseException:
        _remove_download_archive(archive_name)
        raise

    return GeneratedDownload(
        Path(archive_name),
        media_type="application/zip",
        filename=f"change-result-{result_id}.zip",
        cleanup=partial(_remove_download_archive, archive_name),
    )


def _remove_download_archive(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass
