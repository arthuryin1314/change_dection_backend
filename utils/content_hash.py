import hashlib
import os
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO


@dataclass(frozen=True)
class ContentHash:
    sha256: str
    size: int
    mtime_ns: int


@dataclass(frozen=True)
class FileIdentity:
    device: int
    inode: int
    ctime_ns: int
    size: int
    mtime_ns: int

    @classmethod
    def from_stat(cls, entry: os.stat_result) -> "FileIdentity":
        if not stat.S_ISREG(entry.st_mode) or not entry.st_ino:
            raise OSError("无法确认普通文件的身份")
        return cls(entry.st_dev, entry.st_ino, entry.st_ctime_ns, entry.st_size, entry.st_mtime_ns)

    @classmethod
    def from_path(cls, path: Path, *, follow_symlinks: bool = True) -> "FileIdentity":
        if os.name == "nt":
            from utils.windows_file_identity import path_identity

            return cls(*path_identity(path, follow_symlinks=follow_symlinks))
        return cls.from_stat(path.stat(follow_symlinks=follow_symlinks))

    @classmethod
    def from_stream(cls, stream: BinaryIO) -> "FileIdentity":
        if os.name == "nt":
            from utils.windows_file_identity import stream_identity

            return cls(*stream_identity(stream))
        return cls.from_stat(os.fstat(stream.fileno()))


class ContentChangedError(OSError):
    pass


def _sha256(stream: BinaryIO) -> str:
    digest = hashlib.sha256()
    while chunk := stream.read(8 * 1024 * 1024):
        digest.update(chunk)
    return digest.hexdigest()


def resolve_stable_content_sha256(source: Path, *, follow_symlinks: bool = True) -> tuple[str, FileIdentity]:
    expected = FileIdentity.from_path(source, follow_symlinks=follow_symlinks)
    with source.open("rb") as stream:
        if FileIdentity.from_stream(stream) != expected:
            raise ContentChangedError()
        digest = _sha256(stream)
        if FileIdentity.from_stream(stream) != expected:
            raise ContentChangedError()
    if FileIdentity.from_path(source, follow_symlinks=follow_symlinks) != expected:
        raise ContentChangedError()
    return digest, expected


def resolve_content_sha256(
    path: str | Path,
    *,
    cached_sha256: str | None = None,
    cached_size: int | None = None,
    cached_mtime_ns: int | None = None,
) -> ContentHash:
    source = Path(path)
    stat = source.stat()
    if (
        cached_sha256 is not None
        and cached_size == stat.st_size
        and cached_mtime_ns == stat.st_mtime_ns
    ):
        return ContentHash(cached_sha256, stat.st_size, stat.st_mtime_ns)

    with source.open("rb") as stream:
        digest = _sha256(stream)
    return ContentHash(digest, stat.st_size, stat.st_mtime_ns)
