from contextlib import suppress
from hashlib import sha256
from pathlib import Path
from uuid import uuid4


def read_thumbnail(directory: Path, key: str) -> bytes | None:
    try:
        stored = (directory / f"{key}.thumbnail").read_bytes()
    except OSError:
        return None
    data = stored[32:]
    return data if stored[:32] == sha256(data).digest() else None


def save_thumbnail(directory: Path, key: str, thumbnail: bytes) -> None:
    final = directory / f"{key}.thumbnail"
    staged = final.with_suffix(f".{uuid4().hex}.tmp")
    try:
        directory.mkdir(parents=True, exist_ok=True)
        staged.write_bytes(sha256(thumbnail).digest() + thumbnail)
        staged.replace(final)
    except OSError:
        with suppress(OSError):
            staged.unlink(missing_ok=True)
