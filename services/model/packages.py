"""Bounded ZIP/YAML parsing and stable, archive-metadata-independent identity."""
from dataclasses import dataclass
import hashlib
import json
from pathlib import Path, PurePosixPath
import stat
import struct
from tempfile import TemporaryDirectory
import zlib
from typing import BinaryIO
from zipfile import BadZipFile, ZipFile

from pydantic import ValidationError
import yaml

from schemas.model.manifest import ModelManifest, package_path


class InvalidModelPackage(ValueError):
    def __init__(self, message: str, *, missing_items: list[str] | None = None):
        super().__init__(message)
        self.missing_items = missing_items


class ModelPackageTooLarge(InvalidModelPackage):
    pass


@dataclass(frozen=True)
class PackageLimits:
    archive_bytes: int = 512 * 1024 * 1024
    total_bytes: int = 2 * 1024 * 1024 * 1024
    file_bytes: int = 1024 * 1024 * 1024
    file_count: int = 2000
    compression_ratio: int = 200
    manifest_bytes: int = 64 * 1024


@dataclass(frozen=True)
class PackageAsset:
    path: str
    sha256: str
    source: Path
    size: int
    kind: str


@dataclass(frozen=True)
class ModelPackage:
    manifest: ModelManifest
    assets: tuple[PackageAsset, ...]
    package_sha256: str
    code_config_sha256: str
    weight_sha256: str
    dependency_sha256: str
    manifest_sha256: str
    temporary: TemporaryDirectory

    def close(self):
        self.temporary.cleanup()

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()


def _identity(assets) -> str:
    payload = [[asset.path, asset.sha256] for asset in sorted(assets, key=lambda asset: asset.path)]
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _manifest(content: bytes) -> ModelManifest:
    try:
        depth = 0
        events = 0
        for event in yaml.parse(content):
            events += 1
            if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None:
                raise InvalidModelPackage("manifest 不允许 YAML 锚点或别名")
            if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                depth += 1
            if isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                depth -= 1
            if depth > 12 or events > 5000:
                raise InvalidModelPackage("manifest 嵌套或节点数超限")
        # YAML duplicate fields must not silently override the contract.
        class UniqueLoader(yaml.SafeLoader):
            def construct_mapping(self, node, deep=False):
                result = {}
                for key_node, value_node in node.value:
                    key = self.construct_object(key_node, deep=deep)
                    if not isinstance(key, str) or key in result:
                        raise InvalidModelPackage("manifest 字段必须唯一且使用字符串键")
                    result[key] = self.construct_object(value_node, deep=deep)
                return result
        return ModelManifest.model_validate(yaml.load(content, Loader=UniqueLoader))
    except (yaml.YAMLError, ValidationError, UnicodeError, RecursionError) as exc:
        raise InvalidModelPackage("manifest 格式或推理契约无效") from exc


def parse_model_package(source: BinaryIO, limits: PackageLimits = PackageLimits()) -> ModelPackage:
    temporary = TemporaryDirectory(prefix="model-package-")
    try:
        return _parse_package(source, limits, temporary)
    except BaseException:
        temporary.cleanup()
        raise


def _parse_package(source: BinaryIO, limits: PackageLimits, temporary: TemporaryDirectory) -> ModelPackage:
    source.seek(0, 2)
    archive_size = source.tell()
    if archive_size > limits.archive_bytes:
        raise ModelPackageTooLarge("压缩包大小超限")
    # Bound the central-directory allocation before ZipFile reads it into RAM.
    source.seek(max(0, archive_size - 65557))
    tail = source.read(65557)
    offset = tail.rfind(b"PK\x05\x06")
    if offset < 0 or len(tail) - offset < 22:
        raise InvalidModelPackage("无法读取 ZIP 模型包，请重新打包后上传")
    # ZipFile accepts ZIP64's adjacent locator even when ordinary EOCD fields
    # are not sentinels. Check at its absolute position: a maximum-length ZIP
    # comment can push the locator outside the tail buffer read above.
    end_position = max(0, archive_size - 65557) + offset
    preceding_size = min(end_position, 76)
    source.seek(end_position - preceding_size)
    preceding = source.read(preceding_size)
    if (preceding[-20:-16] == b"PK\x06\x07"
            or preceding[-56:-52] == b"PK\x06\x06"
            or preceding[-76:-72] == b"PK\x06\x06"):
        raise InvalidModelPackage("不支持 ZIP64 模型包")
    count, directory_size = struct.unpack_from("<HI", tail, offset + 10)
    if count == 65535 or directory_size == 0xffffffff:
        raise InvalidModelPackage("不支持 ZIP64 模型包")
    if count > limits.file_count or directory_size > limits.file_count * 1024:
        raise ModelPackageTooLarge("ZIP 中央目录或文件数超限")
    source.seek(0)
    contents = {}
    hashes = {}
    sizes = {}
    seen = set()
    try:
        with ZipFile(source) as archive:
            entries = archive.infolist()
            if len(entries) > limits.file_count:
                raise ModelPackageTooLarge("包内文件数超限")
            total = 0
            for info in entries:
                if info.orig_filename != info.filename:
                    raise InvalidModelPackage("ZIP 文件名包含非规范分隔符或空字符")
                name = info.filename.rstrip("/") if info.is_dir() else info.filename
                try:
                    package_path(name)
                except ValueError as exc:
                    raise InvalidModelPackage("包内包含非法路径") from exc
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode) or (stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR)):
                    raise InvalidModelPackage("包内不允许链接或特殊文件")
                if name in seen:
                    raise InvalidModelPackage("包内路径重复")
                seen.add(name)
                if info.flag_bits & 1:
                    raise InvalidModelPackage("不支持加密 ZIP")
                if any(part.lower() in {".git", "__pycache__", ".venv", "node_modules", "logs", "datasets", "training"} for part in PurePosixPath(name).parts):
                    raise InvalidModelPackage("模型包包含训练、缓存或开发目录")
                if info.is_dir():
                    continue
                if PurePosixPath(name).suffix.lower() not in {".py", ".pth", ".pt", ".onnx", ".safetensors", ".bin", ".ckpt", ".json", ".yml", ".yaml", ".toml"}:
                    raise InvalidModelPackage("包内包含不允许的文件类型")
                if info.file_size > limits.file_bytes or info.file_size > max(info.compress_size, 1) * limits.compression_ratio:
                    raise ModelPackageTooLarge("包内单文件大小或压缩比超限")
                if name == "manifest.yml" and info.file_size > limits.manifest_bytes:
                    raise ModelPackageTooLarge("manifest 大小超限")
                size = 0
                digest = hashlib.sha256()
                target = Path(temporary.name) / str(len(contents))
                with archive.open(info) as member, target.open("xb") as output:
                    while chunk := member.read(1024 * 1024):
                        size += len(chunk)
                        total += len(chunk)
                        if size > limits.file_bytes or total > limits.total_bytes:
                            raise ModelPackageTooLarge("解压后文件大小超限")
                        if name == "manifest.yml" and size > limits.manifest_bytes:
                            raise ModelPackageTooLarge("manifest 大小超限")
                        digest.update(chunk)
                        output.write(chunk)
                contents[name] = target
                hashes[name] = digest.hexdigest()
                sizes[name] = size
    except (BadZipFile, NotImplementedError, RuntimeError, EOFError, zlib.error) as exc:
        raise InvalidModelPackage("无效或不支持的 ZIP 模型包") from exc
    missing = sorted({"manifest.yml", "environment.yml"} - contents.keys())
    if missing:
        raise InvalidModelPackage("模型包缺少文件，请补齐后重新打包上传", missing_items=missing)
    manifest = _manifest(contents["manifest.yml"].read_bytes())
    entry = manifest.entrypoint.split(":")[0].replace(".", "/") + ".py"
    missing = sorted({entry, *manifest.weights, *manifest.configs} - contents.keys())
    if missing:
        raise InvalidModelPackage("模型包缺少文件，请补齐后重新打包上传", missing_items=missing)
    assets = []
    for path, source_file in contents.items():
        suffix = PurePosixPath(path).suffix.lower()
        if path == "manifest.yml":
            kind = "manifest"
        elif path == "environment.yml":
            kind = "dependency"
        elif path in manifest.weights and suffix in {".pth", ".pt", ".onnx", ".safetensors", ".bin", ".ckpt"}:
            kind = "weight"
        elif path in manifest.configs and suffix in {".json", ".yml", ".yaml", ".toml"}:
            kind = "config"
        elif suffix == ".py" and path not in manifest.weights + manifest.configs:
            kind = "code"
        else:
            raise InvalidModelPackage("包内包含不允许的文件类型或未声明资产")
        assets.append(PackageAsset(path, hashes[path], source_file, sizes[path], kind))
    indexed_assets = {asset.path: asset for asset in assets}
    if any(indexed_assets[path].kind != "weight" or indexed_assets[path].size == 0 for path in manifest.weights):
        raise InvalidModelPackage("weights 必须引用非空权重文件，不能引用包元数据")
    if any(indexed_assets[path].kind != "config" for path in manifest.configs):
        raise InvalidModelPackage("configs 必须引用配置文件，不能引用包元数据")
    return ModelPackage(
        manifest, tuple(assets), _identity(assets),
        _identity([asset for asset in assets if asset.kind in {"code", "config", "manifest", "dependency"}]),
        _identity([asset for asset in assets if asset.kind == "weight"]),
        _identity([asset for asset in assets if asset.kind == "dependency"]),
        hashes["manifest.yml"], temporary,
    )
