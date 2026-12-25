"""Bounded ZIP/YAML parsing and stable, archive-metadata-independent identity."""
from collections.abc import Iterable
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


_MISSING_PACKAGE_ITEMS = (
    "模型包缺少文件。请核对 ZIP 根目录的 manifest.yml 和 environment.yml，再按 entrypoint、weights、configs 补齐对应文件。"
)
_UNSUPPORTED_ZIP64_MESSAGE = "平台不支持 ZIP64，请改用普通 ZIP 重新打包上传。"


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


def format_package_size(size: int) -> str:
    for unit, scale in (("GB", 1024**3), ("MB", 1024**2)):
        if size >= scale:
            whole, remainder = divmod(size, scale)
            if remainder == 0:
                return f"{whole} {unit}"
            return f"{size / scale:.2f} {unit}（{size} 字节）"
    return f"{size} 字节"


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


def package_identity(paths_and_hashes: Iterable[tuple[str, str]]) -> str:
    payload = sorted(paths_and_hashes)
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode()).hexdigest()


def _display_filename(path: str) -> str:
    name = PurePosixPath(path).name
    return repr(name if len(name) <= 120 else name[:119] + "…")


def parse_model_manifest(content: bytes) -> ModelManifest:
    invalid_manifest = (
        "manifest.yml 解析或校验失败。请核对 YAML 格式、字段名和取值类型，并对照打包说明检查模型入口、输入和输出。"
    )
    try:
        depth = 0
        events = 0
        for event in yaml.parse(content):
            events += 1
            if isinstance(event, yaml.AliasEvent) or getattr(event, "anchor", None) is not None:
                raise InvalidModelPackage("请在 manifest.yml 中直接填写各项内容，去掉 YAML 锚点和别名，再重新打包上传。")
            if isinstance(event, (yaml.MappingStartEvent, yaml.SequenceStartEvent)):
                depth += 1
            if isinstance(event, (yaml.MappingEndEvent, yaml.SequenceEndEvent)):
                depth -= 1
            if depth > 12 or events > 5000:
                raise InvalidModelPackage("manifest.yml 嵌套超过 12 层，或 YAML 解析事件超过 5000 个。请减少嵌套或精简内容后重新打包上传。")
        # YAML duplicate fields must not silently override the contract.
        class UniqueLoader(yaml.SafeLoader):
            def construct_mapping(self, node, deep=False):
                result = {}
                for key_node, value_node in node.value:
                    key = self.construct_object(key_node, deep=deep)
                    if not isinstance(key, str) or key in result:
                        raise InvalidModelPackage("请检查 manifest.yml，同一层的字段名不能重复，字段名要用文本填写。")
                    result[key] = self.construct_object(value_node, deep=deep)
                return result
        return ModelManifest.model_validate(yaml.load(content, Loader=UniqueLoader))
    except ValidationError as exc:
        issue = exc.errors(include_input=False, include_context=False, include_url=False)[0]
        message = issue["msg"] if issue["type"] == "manifest_contract" else invalid_manifest
        raise InvalidModelPackage(message) from exc
    except (yaml.YAMLError, UnicodeError, RecursionError) as exc:
        raise InvalidModelPackage(invalid_manifest) from exc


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
        raise ModelPackageTooLarge(
            f"压缩包有 {format_package_size(archive_size)}，超过 {format_package_size(limits.archive_bytes)} 的上传上限。"
            "请精简文件后重新打包上传。"
        )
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
        raise InvalidModelPackage(_UNSUPPORTED_ZIP64_MESSAGE)
    count, directory_size = struct.unpack_from("<HI", tail, offset + 10)
    if count == 65535 or directory_size == 0xffffffff:
        raise InvalidModelPackage(_UNSUPPORTED_ZIP64_MESSAGE)
    if count > limits.file_count:
        raise ModelPackageTooLarge(
            f"ZIP 内共有 {count} 个文件和目录，上限为 {limits.file_count} 个。请移除推理不需要的内容后重新打包上传。"
        )
    directory_limit = limits.file_count * 1024
    if directory_size > directory_limit:
        raise ModelPackageTooLarge(
            f"ZIP 目录信息为 {format_package_size(directory_size)}，上限为 {format_package_size(directory_limit)}。"
            "请精简文件、缩短路径后重新打包上传。"
        )
    source.seek(0)
    contents: dict[str, Path] = {}
    hashes = {}
    sizes = {}
    seen = set()
    try:
        with ZipFile(source) as archive:
            entries = archive.infolist()
            if len(entries) > limits.file_count:
                raise ModelPackageTooLarge(
                    f"ZIP 内共有 {len(entries)} 个文件和目录，上限为 {limits.file_count} 个。"
                    "请移除推理不需要的内容后重新打包上传。"
                )
            total = 0
            for info in entries:
                if info.orig_filename != info.filename:
                    raise InvalidModelPackage("ZIP 内的文件名有误。请用 / 分隔目录，去掉空字符后重新打包上传。")
                name = info.filename.rstrip("/") if info.is_dir() else info.filename
                try:
                    package_path(name)
                except ValueError as exc:
                    raise InvalidModelPackage("ZIP 内请用 / 分隔相对路径，去掉盘符、冒号、反斜杠、控制字符、空路径段及 .、.. 目录。") from exc
                mode = info.external_attr >> 16
                if stat.S_ISLNK(mode) or (stat.S_IFMT(mode) not in (0, stat.S_IFREG, stat.S_IFDIR)):
                    raise InvalidModelPackage("压缩包内有链接或特殊文件。请将它们换成实际文件后重新打包上传。")
                if name in seen:
                    raise InvalidModelPackage("压缩包内有多个文件或目录使用同一路径。请去掉重复项后重新打包上传。")
                seen.add(name)
                if info.flag_bits & 1:
                    raise InvalidModelPackage("当前不支持加密的 ZIP。请取消密码保护后重新打包上传。")
                if any(part.lower() in {".git", "__pycache__", ".venv", "node_modules", "logs", "datasets", "training"} for part in PurePosixPath(name).parts):
                    raise InvalidModelPackage("请移除 ZIP 中的 .git、__pycache__、.venv、node_modules、logs、datasets 或 training 目录后重新打包上传。")
                if info.is_dir():
                    continue
                if PurePosixPath(name).suffix.lower() not in {".py", ".pth", ".pt", ".onnx", ".safetensors", ".bin", ".ckpt", ".json", ".yml", ".yaml", ".toml"}:
                    raise InvalidModelPackage("ZIP 仅支持 .py、.pth、.pt、.onnx、.safetensors、.bin、.ckpt、.json、.yml、.yaml 和 .toml，请移除其他类型的文件。")
                if info.file_size > limits.file_bytes:
                    raise ModelPackageTooLarge(
                        f"文件 {_display_filename(name)} 解压后有 {format_package_size(info.file_size)}，"
                        f"超过单文件上限 {format_package_size(limits.file_bytes)}。"
                        "请精简该文件后重新打包上传。"
                    )
                compressed_size = max(info.compress_size, 1)
                if info.file_size > compressed_size * limits.compression_ratio:
                    raise ModelPackageTooLarge(
                        f"文件 {_display_filename(name)} 压缩前为 {format_package_size(info.file_size)}，"
                        f"压缩后为 {format_package_size(info.compress_size)}，压缩比超过 {limits.compression_ratio} 倍。"
                        "请降低压缩程度后重新打包上传。"
                    )
                if name == "manifest.yml" and info.file_size > limits.manifest_bytes:
                    raise ModelPackageTooLarge(
                        f"manifest.yml 有 {info.file_size} 字节，超过 {limits.manifest_bytes} 字节的上限。请精简后重新打包上传。"
                    )
                size = 0
                digest = hashlib.sha256()
                target = Path(temporary.name) / str(len(contents))
                with archive.open(info) as member, target.open("xb") as output:
                    while chunk := member.read(1024 * 1024):
                        size += len(chunk)
                        total += len(chunk)
                        if size > limits.file_bytes:
                            raise ModelPackageTooLarge(
                                f"文件 {_display_filename(name)} 已解压 {format_package_size(size)}，"
                                f"超过单文件上限 {format_package_size(limits.file_bytes)}。"
                                "请精简该文件后重新打包上传。"
                            )
                        if total > limits.total_bytes:
                            raise ModelPackageTooLarge(
                                f"解压文件 {_display_filename(name)} 时，已解压的内容共 {format_package_size(total)}，"
                                f"超过压缩包解压总量上限 {format_package_size(limits.total_bytes)}。请精简文件后重新打包上传。"
                            )
                        if name == "manifest.yml" and size > limits.manifest_bytes:
                            raise ModelPackageTooLarge(
                                f"manifest.yml 已解压 {size} 字节，超过 {limits.manifest_bytes} 字节的上限。请精简后重新打包上传。"
                            )
                        digest.update(chunk)
                        output.write(chunk)
                contents[name] = target
                hashes[name] = digest.hexdigest()
                sizes[name] = size
    except (BadZipFile, NotImplementedError, RuntimeError, EOFError, zlib.error) as exc:
        raise InvalidModelPackage("ZIP 无效或压缩方式不受支持，请重新打包为普通 ZIP 后上传") from exc
    missing = sorted({"manifest.yml", "environment.yml"} - contents.keys())
    if missing:
        raise InvalidModelPackage(_MISSING_PACKAGE_ITEMS, missing_items=missing)
    manifest = parse_model_manifest(contents["manifest.yml"].read_bytes())
    entry = manifest.entrypoint.split(":")[0].replace(".", "/") + ".py"
    missing = sorted({entry, *manifest.weights, *manifest.configs} - contents.keys())
    if missing:
        raise InvalidModelPackage(_MISSING_PACKAGE_ITEMS, missing_items=missing)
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
            raise InvalidModelPackage("ZIP 内有未声明或类型不符的文件。请按实际路径把权重和配置分别列入 manifest.yml 的 weights 和 configs，移除多余文件。")
        assets.append(PackageAsset(path, hashes[path], source_file, sizes[path], kind))
    indexed_assets = {asset.path: asset for asset in assets}
    if any(indexed_assets[path].kind != "weight" or indexed_assets[path].size == 0 for path in manifest.weights):
        raise InvalidModelPackage("请检查 manifest.yml 中的 weights，确保每个路径都指向包内实际使用的权重文件，且文件不为空。")
    if any(indexed_assets[path].kind != "config" for path in manifest.configs):
        raise InvalidModelPackage("请在 manifest.yml 的 configs 中填写模型配置文件路径，去掉 manifest.yml 或 environment.yml。")
    return ModelPackage(
        manifest, tuple(assets), package_identity(hashes.items()),
        package_identity((a.path, a.sha256) for a in assets if a.kind in {"code", "config", "manifest", "dependency"}),
        package_identity((a.path, a.sha256) for a in assets if a.kind == "weight"),
        package_identity((a.path, a.sha256) for a in assets if a.kind == "dependency"),
        hashes["manifest.yml"], temporary,
    )
