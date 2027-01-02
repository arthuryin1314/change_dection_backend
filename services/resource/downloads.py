import asyncio
from collections import Counter
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from utils.content_hash import FileIdentity


@dataclass(frozen=True)
class ResourceDownload:
    path: Path | None
    user_id: int
    target: tuple[str, str]


_active_paths: Counter[ResourceDownload] = Counter()


async def same_file(path: Path, expected: FileIdentity) -> bool:
    try:
        return await asyncio.to_thread(FileIdentity.from_path, path) == expected
    except OSError:
        return False


async def lease(db: AsyncSession, path: Path | None, user_id: int, target: tuple[str, str]) -> ResourceDownload:
    # Account mutations can proceed once the stream is registered.
    download = ResourceDownload(path, user_id, target)
    _active_paths[download] += 1
    try:
        await db.rollback()
    except BaseException:
        release(download)
        raise
    return download


def release(download: ResourceDownload) -> None:
    _active_paths[download] -= 1
    if not _active_paths[download]:
        del _active_paths[download]


def account_transfers(user_id: int) -> list[tuple[str, str]]:
    return [download.target for download in _active_paths.elements() if download.user_id == user_id]


def downloading_from(directory: Path) -> bool:
    return any(download.path is not None and download.path.is_relative_to(directory) for download in _active_paths)
