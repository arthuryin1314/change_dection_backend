import asyncio
import os
from pathlib import Path
import re
import shutil
from typing import BinaryIO, ContextManager, Iterable, Protocol
from uuid import uuid4

from fastapi import UploadFile

from services.model_packages import PackageAsset


CHUNK_SIZE = 1024 * 1024


class ModelAssetTooLargeError(ValueError):
    def __init__(self, max_size: int):
        super().__init__(f"model asset exceeds {max_size} bytes")
        self.max_size = max_size


def _copy_with_limit(source: BinaryIO, save_path: Path, max_size: int) -> None:
    size = 0
    with save_path.open("wb") as output:
        while chunk := source.read(CHUNK_SIZE):
            size += len(chunk)
            if size > max_size:
                raise ModelAssetTooLargeError(max_size)
            output.write(chunk)


async def save_upload_file(
    upload_file: UploadFile,
    root_dir: Path,
    user_id: int,
    max_size: int,
) -> Path:
    if upload_file.filename is None:
        raise ValueError("uploaded asset has no filename")
    filename = Path(upload_file.filename.replace("\\", "/")).name
    if not filename:
        raise ValueError("uploaded asset has no basename")
    revision_dir = root_dir.resolve() / str(user_id) / uuid4().hex
    save_path = revision_dir / filename

    revision_dir.mkdir(parents=True, exist_ok=False)
    try:
        await upload_file.seek(0)
        await asyncio.to_thread(
            _copy_with_limit,
            upload_file.file,
            save_path,
            max_size,
        )
    except Exception:
        save_path.unlink(missing_ok=True)
        try:
            revision_dir.rmdir()
        except OSError:
            pass
        raise

    return save_path


class ModelAssetStore(Protocol):
    """Private asset boundary; the database stores opaque keys, never host paths."""
    def put(self, assets: Iterable[PackageAsset]) -> str: ...
    def open_asset(self, key: str, sha256: str) -> ContextManager[BinaryIO]: ...
    def remove(self, key: str) -> None: ...


class LocalModelAssetStore:
    def __init__(self, root: Path):
        self.root = root.resolve()

    def _directory(self, key: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{32}", key):
            raise ValueError("无效资产存储标识")
        return self.root / key

    def put(self, assets: Iterable[PackageAsset]) -> str:
        self.root.mkdir(parents=True, exist_ok=True, mode=0o700)
        key = uuid4().hex
        staging = self.root / (".staging-" + key)
        staging.mkdir(mode=0o700)
        try:
            for asset in assets:
                if not re.fullmatch(r"[a-f0-9]{64}", asset.sha256):
                    raise ValueError("无效资产哈希")
                path = staging / asset.sha256
                if path.exists():
                    continue
                with path.open("xb") as stream, asset.source.open("rb") as source:
                    shutil.copyfileobj(source, stream, CHUNK_SIZE)
                    stream.flush()
                    os.fsync(stream.fileno())
            # A unique namespace makes rollback cleanup independent of concurrent
            # versions; identical blobs within the version are stored once.
            staging.rename(self._directory(key))
            return key
        except BaseException:
            shutil.rmtree(staging)
            raise

    def asset_path(self, key: str, sha256: str) -> Path:
        if not re.fullmatch(r"[a-f0-9]{64}", sha256):
            raise ValueError("无效资产哈希")
        return self._directory(key) / sha256

    def open_asset(self, key: str, sha256: str) -> ContextManager[BinaryIO]:
        return self.asset_path(key, sha256).open("rb")

    def remove(self, key: str) -> None:
        directory = self._directory(key)
        if directory.exists():
            shutil.rmtree(directory)


def get_model_asset_store() -> ModelAssetStore:
    return LocalModelAssetStore(Path(os.environ.get("MODEL_ASSET_DIR", "uploads/private-model-assets")))
