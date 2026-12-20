import asyncio
import logging
import os
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from crud.change import results as crud_results
from services.change.orchestration import artifact_root
from services.change.errors import ChangeResultError
from services.change.vector_export import export_classification_change_vector
from utils.gis.raster_vector_export import VectorFormat


logger = logging.getLogger(__name__)
# GDAL polygonization can hold large allocations for each result.
_vector_export_semaphore = asyncio.Semaphore(1)
_DOWNLOAD_FILENAMES = {
    "transition_geotiff": "transition.tif",
    "visualization_png": "visualization.png",
    "legend": "legend.json",
}


@dataclass(frozen=True)
class GeneratedDownload:
    path: Path
    media_type: str
    filename: str
    cleanup: Callable[[], None]


def artifact_path(row, artifact_name: str) -> tuple[Path, str]:
    metadata = getattr(row, "artifact_metadata", None)
    if not isinstance(metadata, dict):
        raise ChangeResultError(404, "变化结果 artifact 不存在")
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
        raise ChangeResultError(404, "变化结果 artifact 不存在")
    root = artifact_root().resolve()
    path = (root / str(row.id) / artifact_name).resolve()
    if path.parent != (root / str(row.id)).resolve() or not path.is_file():
        raise ChangeResultError(404, "变化结果 artifact 文件不存在")
    return path, item["media_type"]


def _download_artifact_paths(row) -> list[tuple[str, Path]]:
    """Resolve the persisted artifact set without deriving a new result."""
    metadata = getattr(row, "artifact_metadata", None)
    if not isinstance(metadata, dict) or metadata.get("artifact_version") is None:
        raise ChangeResultError(404, "该变化结果没有可下载的 artifact（legacy 结果）")
    root = artifact_root().resolve()
    result_directory = (root / str(row.id)).resolve()
    if result_directory.parent != root:
        raise ChangeResultError(404, "变化结果 artifact 不存在")

    paths = []
    for key, item in metadata.items():
        if key == "artifact_version":
            continue
        if key not in _DOWNLOAD_FILENAMES or not isinstance(item, dict):
            continue
        filename = item.get("filename")
        if filename != _DOWNLOAD_FILENAMES[key] or Path(filename).name != filename:
            raise ChangeResultError(404, "变化结果 artifact 不存在")
        path = (result_directory / filename).resolve()
        if path.parent != result_directory or not path.is_file():
            raise ChangeResultError(404, "变化结果 artifact 文件不存在")
        paths.append((filename, path))

    if len(paths) != 3 or {filename for filename, _ in paths} != {
        "transition.tif",
        "visualization.png",
        "legend.json",
    }:
        raise ChangeResultError(404, "变化结果 artifact 不完整，无法下载")
    return paths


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
    filename = _DOWNLOAD_FILENAMES["transition_geotiff"]
    if not isinstance(item, dict) or item.get("filename") != filename:
        raise ChangeResultError(409, missing_raster)
    await db.rollback()

    def make_download() -> GeneratedDownload:
        root = artifact_root().resolve()
        directory = (root / str(result_id)).resolve()
        raster_path = (directory / filename).resolve()
        if directory.parent != root or raster_path.parent != directory or not raster_path.is_file():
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
