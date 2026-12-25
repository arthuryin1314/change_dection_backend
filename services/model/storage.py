import asyncio
from collections import OrderedDict
from dataclasses import dataclass
import hashlib
import os
from pathlib import Path
import re
import shutil
from threading import Lock
from typing import BinaryIO, ContextManager, Iterable, Protocol
from uuid import uuid4

from fastapi import UploadFile
from pydantic import ValidationError

from models.system_models import SystemModelVersion
from schemas.model.manifest import ModelManifest
from services.model.packages import InvalidModelPackage, PackageAsset, package_identity, parse_model_manifest
from utils.content_hash import FileIdentity


CHUNK_SIZE = 1024 * 1024
_VERIFIED_ASSET_LIMIT = 4096
_verified_assets: OrderedDict[tuple[str, FileIdentity], None] = OrderedDict()
_verified_assets_lock = Lock()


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
    def asset_signature(self, key: str, sha256: str) -> FileIdentity: ...
    def remove(self, key: str) -> None: ...


class InvalidModelAssets(ValueError):
    pass


@dataclass(frozen=True)
class VerifiedModelAssets:
    version_id: int
    package_sha256: str
    storage_key: str
    files: tuple[tuple[str, FileIdentity], ...]

    def matches(self, version: SystemModelVersion, store: ModelAssetStore) -> bool:
        if (version.id, version.package_sha256, version.storage_key) != (self.version_id, self.package_sha256, self.storage_key):
            return False
        try:
            return all(store.asset_signature(self.storage_key, sha256) == signature for sha256, signature in self.files)
        except OSError:
            return False


def _verify_asset(stream: BinaryIO, sha256: str, signature: FileIdentity, *, force: bool) -> None:
    cache_key = (sha256, signature)
    if not force:
        with _verified_assets_lock:
            if cache_key in _verified_assets:
                _verified_assets.move_to_end(cache_key)
                return
    digest = hashlib.sha256()
    while chunk := stream.read(CHUNK_SIZE):
        digest.update(chunk)
    if digest.hexdigest() != sha256 or FileIdentity.from_stat(os.fstat(stream.fileno())) != signature:
        raise InvalidModelAssets("该版本的模型文件发生变化。请重新上传新版本并验证。")
    with _verified_assets_lock:
        _verified_assets[cache_key] = None
        _verified_assets.move_to_end(cache_key)
        if len(_verified_assets) > _VERIFIED_ASSET_LIMIT:
            _verified_assets.popitem(last=False)


def check_model_version_assets(
    version: SystemModelVersion, store: ModelAssetStore, *, force_recheck: bool = False,
) -> VerifiedModelAssets:
    """Verify the package contents outside the account/model row locks."""
    storage_key, package_sha256 = version.storage_key, version.package_sha256
    if storage_key is None or package_sha256 is None or version.manifest_sha256 is None or not version.asset_index:
        raise InvalidModelAssets("该版本的模型包记录不完整。请重新上传新版本并验证。")

    try:
        manifest = ModelManifest.model_validate(version.manifest)
    except ValidationError as exc:
        raise InvalidModelAssets("该版本的清单记录异常。请重新上传新版本并验证。") from exc
    assets = {asset["path"]: asset for asset in version.asset_index}
    entrypoint = manifest.entrypoint.split(":", 1)[0].replace(".", "/") + ".py"
    required_paths = {"manifest.yml", "environment.yml", entrypoint, *manifest.weights, *manifest.configs}
    if (len(assets) != len(version.asset_index) or not required_paths.issubset(assets)
            or assets["manifest.yml"]["sha256"] != version.manifest_sha256
            or package_identity((path, asset["sha256"]) for path, asset in assets.items()) != package_sha256):
        raise InvalidModelAssets("该版本的模型包或清单记录与原验证版本不符。请重新上传新版本并验证。")

    signatures: dict[str, FileIdentity] = {}
    try:
        for path, asset in assets.items():
            with store.open_asset(storage_key, asset["sha256"]) as stream:
                signature = FileIdentity.from_stat(os.fstat(stream.fileno()))
                if signature.size != asset["size"]:
                    raise InvalidModelAssets("该版本的模型文件发生变化。请重新上传新版本并验证。")
                _verify_asset(stream, asset["sha256"], signature, force=force_recheck)
                signatures[asset["sha256"]] = signature
                if path == "manifest.yml":
                    stream.seek(0)
                    if parse_model_manifest(stream.read()) != manifest:
                        raise InvalidModelAssets("该版本的清单与原验证版本不符。请重新上传新版本并验证。")
    except FileNotFoundError as exc:
        raise InvalidModelAssets("该版本的模型文件缺失。请联系开发人员核对文件，或上传新版本并验证。") from exc
    except OSError as exc:
        raise InvalidModelAssets("该版本的模型文件暂时无法读取。请联系开发人员核对文件后再试。") from exc
    except InvalidModelPackage as exc:
        raise InvalidModelAssets("该版本的清单无法解析。请重新上传新版本并验证。") from exc
    verified = VerifiedModelAssets(version.id, package_sha256, storage_key, tuple(signatures.items()))
    if not verified.matches(version, store):
        raise InvalidModelAssets("该版本的模型文件发生变化。请重新上传新版本并验证。")
    return verified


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

    def asset_signature(self, key: str, sha256: str) -> FileIdentity:
        return FileIdentity.from_stat(self.asset_path(key, sha256).stat())

    def remove(self, key: str) -> None:
        directory = self._directory(key)
        if directory.exists():
            shutil.rmtree(directory)


def get_model_asset_store() -> ModelAssetStore:
    return LocalModelAssetStore(Path(os.environ.get("MODEL_ASSET_DIR", "uploads/private-model-assets")))
