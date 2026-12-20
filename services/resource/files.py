import errno
import os
from pathlib import Path
import stat
from typing import Literal, TypedDict


FileIdentity = list[int] | Literal["unverified"] | None


class DirectorySnapshot(TypedDict):
    files: dict[str, FileIdentity]
    directories: dict[str, list[int]]


def _mtime_ns(info: os.stat_result) -> int:
    return max(info.st_mtime_ns, info.st_ctime_ns, getattr(info, "st_birthtime_ns", 0))


def _file_identity(info: os.stat_result, before_ns: int | None, *, newer_is_unverified: bool = False) -> FileIdentity:
    if before_ns is not None and (changed := _mtime_ns(info)) >= before_ns:
        if newer_is_unverified or before_ns == 0 or changed < before_ns + 1_000_000_000:
            return "unverified"
        return None
    return [
        info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, info.st_ctime_ns,
        getattr(info, "st_birthtime_ns", 0),
    ]


def _directory_identity(info: os.stat_result) -> list[int]:
    return [info.st_dev, info.st_ino, getattr(info, "st_birthtime_ns", 0)]


def snapshot_file(path: Path, *, before_ns: int | None = None, newer_is_unverified: bool = False) -> FileIdentity:
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if stat.S_ISREG(info.st_mode):
        return _file_identity(info, before_ns, newer_is_unverified=newer_is_unverified)
    return None


def snapshot_directory(directory: Path, *, before_ns: int | None = None) -> DirectorySnapshot:
    result: DirectorySnapshot = {"files": {}, "directories": {}}
    if directory.resolve() != directory:
        return result

    def visit(path: Path) -> None:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return
        if path.resolve() != path:
            return
        relative = str(path.relative_to(directory))
        if stat.S_ISDIR(info.st_mode):
            if before_ns is None or _mtime_ns(info) < before_ns:
                result["directories"][relative] = _directory_identity(info)
            for child in path.iterdir():
                visit(child)
        elif stat.S_ISREG(info.st_mode):
            result["files"][relative] = _file_identity(info, before_ns)

    visit(directory)
    return result


def remove_file(path: Path, identity: FileIdentity) -> bool:
    if identity is None:
        return True
    try:
        current = snapshot_file(path)
        if identity == "unverified":
            return current is None
        if current == identity:
            path.unlink(missing_ok=True)
    except OSError:
        return False
    return True


def remove_directory(directory: Path, snapshot: DirectorySnapshot) -> bool:
    if directory.resolve() != directory:
        return True

    pending = False
    for relative, identity in snapshot["files"].items():
        path = directory / relative
        if path.is_relative_to(directory) and path.resolve() == path and not remove_file(path, identity):
            pending = True
    if pending:
        return False

    for relative in reversed(snapshot["directories"]):
        path = directory / relative
        if not path.is_relative_to(directory) or path.resolve() != path:
            continue
        try:
            if _directory_identity(path.lstat()) == snapshot["directories"][relative]:
                path.rmdir()
        except FileNotFoundError:
            continue
        except OSError as exc:
            if exc.errno != errno.ENOTEMPTY:
                pending = True
    return not pending
