import asyncio
import os
import tempfile
import zipfile
from collections.abc import Callable
from dataclasses import dataclass
from functools import partial
from pathlib import Path

from anyio import CancelScope
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from schemas.change.status import SUCCEEDED
from services.change.artifact_access import check_mapping_access, readable_artifact_path, verify_legacy_artifact_metadata
from services.change.artifacts import ARTIFACT_FILES
from services.change.errors import ChangeResultError
from services.change.storage import artifact_root
from services.resource.heavy_tasks import heavy_tasks
from utils.gis.classification_storage import RasterGrid, saved_raster_grid


@dataclass(frozen=True)
class GeneratedDownload:
    path: Path
    media_type: str
    filename: str
    cleanup: Callable[[], None]


def artifact_path(row, artifact_name: str) -> tuple[Path, str]:
    for kind, (filename, media_type) in ARTIFACT_FILES.items():
        if filename == artifact_name:
            grid = saved_raster_grid(row) if kind == "transition_geotiff" else None
            return readable_artifact_path(row.id, row.artifact_metadata, kind, grid), media_type
    raise ChangeResultError(404, "找不到所选成果，请返回任务结果查看可用文件")


async def create_zip(db: AsyncSession, row) -> GeneratedDownload:
    check_mapping_access(row, "zip")
    result_id = row.id
    user_id = row.user_id
    grid = saved_raster_grid(row)
    metadata = await verify_legacy_artifact_metadata(db, row)
    if not isinstance(metadata, dict) or metadata.get("artifact_version") is None:
        raise ChangeResultError(404, "这条历史记录未保存可下载的文件，仍可查看已有结果")
    if not ARTIFACT_FILES.keys() <= metadata.keys():
        missing = [filename for kind, (filename, _) in ARTIFACT_FILES.items() if kind not in metadata]
        raise ChangeResultError(404, "这条记录缺少部分结果文件，无法下载完整的 ZIP。请尝试单独下载需要的文件。", {
            "error_code": "ARTIFACT_UNAVAILABLE", "status": SUCCEEDED, "result_id": result_id,
            "missing_items": missing, "actions": ["check_result"],
        })
    await db.rollback()
    async with heavy_tasks.slot("cpu", user_id) as slot:
        compression = asyncio.create_task(slot.run_sync(_write_zip, result_id, metadata, grid))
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
        (filename, readable_artifact_path(result_id, metadata, kind, grid, verify_all=True))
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
