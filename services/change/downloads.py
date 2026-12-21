import asyncio
import json
import logging
import os
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

import rasterio
from PIL import Image
from rasterio.errors import RasterioError
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from crud.change import results as crud_results
from services.change.artifacts import NODATA_VALUE
from services.change.errors import ChangeResultError
from services.change.storage import artifact_root, resolve_artifact_file
from services.change.vector_export import export_classification_change_vector
from utils.gis.raster_vector_export import VectorFormat


logger = logging.getLogger(__name__)
# GDAL polygonization can hold large allocations for each result.
_vector_export_semaphore = asyncio.Semaphore(1)
_DOWNLOAD_ARTIFACTS = {
    "transition_geotiff": ("transition.tif", "image/tiff"),
    "visualization_png": ("visualization.png", "image/png"),
    "legend": ("legend.json", "application/json"),
}


@dataclass(frozen=True)
class GeneratedDownload:
    path: Path
    media_type: str
    filename: str
    cleanup: Callable[[], None]


def _check_artifact_file(path: Path, media_type: str) -> None:
    if media_type == "image/tiff":
        with rasterio.open(path) as raster:
            if raster.driver != "GTiff" or raster.crs is None or raster.dtypes != ("uint8",) or raster.nodata != NODATA_VALUE:
                raise ValueError("转移栅格空间信息或格式无效")
    elif media_type == "image/png":
        with Image.open(path, formats=["PNG"]) as image:
            image.verify()
    elif not isinstance(json.loads(path.read_text(encoding="utf-8")), dict):
        raise ValueError("图例必须是 JSON 对象")


def artifact_path(row, artifact_name: str) -> tuple[Path, str]:
    metadata = getattr(row, "artifact_metadata", None)
    if not isinstance(metadata, dict):
        raise ChangeResultError(404, "变化结果 artifact 不存在")
    for key, (filename, media_type) in _DOWNLOAD_ARTIFACTS.items():
        if filename != artifact_name:
            continue
        item = metadata.get(key)
        if not isinstance(item, dict) or item.get("filename") != filename:
            break
        path = resolve_artifact_file(row.id, filename)
        if path is None:
            raise ChangeResultError(404, "变化结果 artifact 文件不存在")
        try:
            _check_artifact_file(path, media_type)
        except (OSError, RasterioError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            raise ChangeResultError(404, "变化结果 artifact 文件损坏或不可读取") from exc
        return path, media_type
    raise ChangeResultError(404, "变化结果 artifact 不存在")


def _download_artifact_paths(row) -> list[tuple[str, Path]]:
    """Resolve the persisted artifact set without deriving a new result."""
    metadata = getattr(row, "artifact_metadata", None)
    if not isinstance(metadata, dict) or metadata.get("artifact_version") is None:
        raise ChangeResultError(404, "该变化结果没有可下载的 artifact（legacy 结果）")
    if not _DOWNLOAD_ARTIFACTS.keys() <= metadata.keys():
        raise ChangeResultError(404, "变化结果 artifact 不完整，无法下载")
    return [(filename, artifact_path(row, filename)[0]) for filename, _ in _DOWNLOAD_ARTIFACTS.values()]


def create_zip(row) -> GeneratedDownload:
    paths = _download_artifact_paths(row)
    root = artifact_root().resolve()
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

    return GeneratedDownload(
        Path(archive_name),
        media_type="application/zip",
        filename=f"change-result-{row.id}.zip",
        cleanup=partial(_remove_download_archive, archive_name),
    )


def _remove_download_archive(path: str) -> None:
    try:
        os.unlink(path)
    except FileNotFoundError:
        pass


async def export_vector(
    db: AsyncSession,
    result_id: int,
    user_id: int,
    file_format: VectorFormat,
) -> GeneratedDownload:
    row = await crud_results.get_succeeded_history_by_id(db, result_id, user_id)
    if row is None:
        raise ChangeResultError(404, "变化结果不存在或无权访问")

    missing_raster = "缺少原始结果栅格，无法导出矢量"
    metadata = row.artifact_metadata
    item = metadata.get("transition_geotiff") if isinstance(metadata, dict) else None
    filename, _ = _DOWNLOAD_ARTIFACTS["transition_geotiff"]
    if not isinstance(item, dict) or item.get("filename") != filename:
        raise ChangeResultError(409, missing_raster)
    await db.rollback()

    def make_download() -> GeneratedDownload:
        raster_path = resolve_artifact_file(result_id, filename)
        if raster_path is None:
            raise ChangeResultError(409, missing_raster)

        temporary = tempfile.TemporaryDirectory(prefix="classification-change-vector-")
        try:
            path = export_classification_change_vector(raster_path, Path(temporary.name), file_format)
            return GeneratedDownload(
                path,
                media_type="application/geopackage+sqlite3" if file_format == "gpkg" else "application/zip",
                filename=f"classification-change-{result_id}{path.suffix}",
                cleanup=temporary.cleanup,
            )
        except Exception:
            temporary.cleanup()
            raise

    try:
        async with _vector_export_semaphore:
            return await run_in_threadpool(make_download)
    except ChangeResultError:
        raise
    except Exception as exc:
        logger.exception("分类对比矢量导出失败 result=%s", result_id)
        raise ChangeResultError(422, "矢量导出失败，请检查原始转移栅格") from exc
