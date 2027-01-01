import asyncio
from collections import Counter
from pathlib import Path

from sqlalchemy.ext.asyncio import AsyncSession

from utils.content_hash import FileIdentity

_active_paths: Counter[Path] = Counter()


async def same_file(path: Path, expected: FileIdentity) -> bool:
    try:
        return await asyncio.to_thread(FileIdentity.from_path, path) == expected
    except OSError:
        return False


async def lease(db: AsyncSession, path: Path) -> None:
    # Account mutations can proceed once the stream is registered.
    _active_paths[path] += 1
    try:
        await db.rollback()
    except BaseException:
        release(path)
        raise


def release(path: Path) -> None:
    _active_paths[path] -= 1
    if not _active_paths[path]:
        del _active_paths[path]


def downloading_from(directory: Path) -> bool:
    return any(path.is_relative_to(directory) for path in _active_paths)
