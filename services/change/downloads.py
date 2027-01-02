import asyncio
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import get_user_by_id
from models.change_results import ChangeResult
from schemas.change.status import SUCCEEDED
from services.change.artifact_access import (
    artifact_source_key, check_mapping_access, readable_artifact_path,
)
from services.change.artifacts import ARTIFACT_FILES, ARTIFACT_VERSION, resolve_saved_artifact
from services.change.errors import ChangeResultError
from services.change.results import get_downloadable_history, get_downloadable_result
from services.resource import downloads
from utils.content_hash import FileIdentity
from utils.gis.classification_storage import RasterGrid, saved_raster_grid


def _artifact_kind_and_media_type(artifact_name: str) -> tuple[str, str]:
    for kind, (filename, media_type) in ARTIFACT_FILES.items():
        if filename == artifact_name:
            return kind, media_type
    raise ChangeResultError(404, "找不到所选成果，请返回任务结果查看可用文件")


def artifact_path(row, artifact_name: str) -> tuple[Path, str]:
    kind, media_type = _artifact_kind_and_media_type(artifact_name)
    grid = saved_raster_grid(row) if kind == "transition_geotiff" else None
    return readable_artifact_path(row.id, row.artifact_metadata, kind, grid), media_type


def _verified_download_path(
    result_id: int, metadata: dict | None, kind: str, grid: RasterGrid | None,
) -> tuple[Path, FileIdentity]:
    path = resolve_saved_artifact(result_id, metadata, kind)
    try:
        expected = FileIdentity.from_path(path)
    except OSError as exc:
        raise _changed_artifact(result_id, ARTIFACT_FILES[kind][0]) from exc
    if readable_artifact_path(result_id, metadata, kind, grid) != path:
        raise _changed_artifact(result_id, ARTIFACT_FILES[kind][0])
    return path, expected


def _changed_artifact(result_id: int, artifact_name: str) -> ChangeResultError:
    return ChangeResultError(409, "成果文件已变化或暂不可读，请刷新后重试", {
        "error_code": "ARTIFACT_UNAVAILABLE", "result_id": result_id, "missing_items": [artifact_name],
    })


async def lease_artifact(
    db: AsyncSession, user_id: int, identity: int | str, artifact_name: str,
) -> tuple[downloads.ResourceDownload, str]:
    async def owned_history() -> ChangeResult:
        if isinstance(identity, int):
            return await get_downloadable_history(db, identity, user_id)
        return await get_downloadable_result(db, identity, user_id)

    row = await owned_history()
    kind, media_type = _artifact_kind_and_media_type(artifact_name)
    result_id, metadata = row.id, cast(dict | None, row.artifact_metadata)
    grid = saved_raster_grid(row) if kind == "transition_geotiff" else None
    await db.rollback()
    path, expected = await asyncio.to_thread(_verified_download_path, result_id, metadata, kind, grid)

    await get_user_by_id(db, user_id, lock=True)
    current = await owned_history()
    current_grid = saved_raster_grid(current) if kind == "transition_geotiff" else None
    if (current.id != result_id or current.artifact_metadata != metadata or current_grid != grid
            or not await downloads.same_file(path, expected)):
        raise _changed_artifact(result_id, artifact_name)
    return await downloads.lease(db, path, user_id, ("classification_change", str(result_id))), media_type


@dataclass(frozen=True)
class ChangeZipSource:
    result_id: int
    metadata: dict
    grid: RasterGrid | None

    def files(self, *, verify: bool, allow_unversioned: bool = False) -> dict[str, Path]:
        paths = {}
        missing = []
        for kind, (filename, _) in ARTIFACT_FILES.items():
            try:
                if verify:
                    paths[filename] = readable_artifact_path(self.result_id, self.metadata, kind, self.grid, verify_all=True)
                else:
                    paths[filename] = resolve_saved_artifact(self.result_id, self.metadata, kind)
            except ChangeResultError:
                missing.append(filename)
        if missing:
            names = "、".join(missing)
            raise ChangeResultError(404, f"成果缺少可用文件（{names}），无法打包 ZIP。还可以单独下载完好的文件。", {
                "error_code": "ARTIFACT_UNAVAILABLE", "status": SUCCEEDED, "result_id": self.result_id,
                "missing_items": missing, "actions": ["check_result"],
            })
        if self.metadata.get("artifact_version") != ARTIFACT_VERSION and not allow_unversioned:
            raise ChangeResultError(404, "无法核实这条历史记录的成果版本，暂时不能打包 ZIP。", {
                "error_code": "CHANGE_MAPPING_UNVERIFIED", "result_id": self.result_id,
            })
        return paths

    def saved_hashes(self) -> dict[str, str]:
        return {filename: self.metadata[kind]["sha256"] for kind, (filename, _) in ARTIFACT_FILES.items()
                if self.metadata[kind].get("sha256") is not None}


def matches_zip_source(row: ChangeResult, source_key: str, *, allow_verified_predecessor: bool = False) -> bool:
    if artifact_source_key(row) == source_key:
        return True
    metadata = row.artifact_metadata
    return (allow_verified_predecessor and isinstance(metadata, dict)
            and metadata.get("verified_from_source_key") == source_key)


def zip_source(row: ChangeResult) -> ChangeZipSource:
    check_mapping_access(row, "zip")
    metadata: dict = row.artifact_metadata if isinstance(row.artifact_metadata, dict) else {}
    return ChangeZipSource(row.id, metadata, saved_raster_grid(row))
