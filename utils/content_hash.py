import hashlib
import os
import stat
from dataclasses import dataclass, replace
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


class ContentChangedError(OSError):
    pass


def _sha256(stream: BinaryIO) -> str:
    digest = hashlib.sha256()
    while chunk := stream.read(8 * 1024 * 1024):
        digest.update(chunk)
    return digest.hexdigest()


def resolve_stable_content_sha256(source: Path) -> tuple[str, FileIdentity]:
    expected = FileIdentity.from_stat(source.stat())
    with source.open("rb") as stream:
        opened = FileIdentity.from_stat(os.fstat(stream.fileno()))
        # Windows path stat may report creation time where fstat reports change time.
        opened_as_path = replace(opened, ctime_ns=expected.ctime_ns) if os.name == "nt" else opened
        if opened_as_path != expected:
            raise ContentChangedError()
        digest = _sha256(stream)
        if FileIdentity.from_stat(os.fstat(stream.fileno())) != opened:
            raise ContentChangedError()
    if FileIdentity.from_stat(source.stat()) != expected:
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
