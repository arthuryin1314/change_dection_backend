from io import BytesIO
from dataclasses import replace
import struct
from zipfile import ZipFile, ZipInfo

import pytest

from tests.support.model_package_fixtures import change_manifest, package_bytes, valid_manifest
from services.model.packages import InvalidModelPackage, ModelPackageTooLarge, PackageLimits, parse_model_package


def test_valid_package_exposes_validated_manifest_and_content_identity():
    package = parse_model_package(BytesIO(package_bytes()))
    assert package.manifest.version == "1.0.0"
    assert package.manifest.inputs == 1
    assert len(package.assets) == 5
    assert len(package.package_sha256) == 64


@pytest.mark.parametrize("path", ["../escape.py", "/root.py", "C:/root.py", "a\\escape.py", "a/../escape.py", "a//escape.py", "x.exe"])
def test_rejects_unsafe_paths_and_unlisted_files(path):
    archive = package_bytes(extra={path: b"bad"})
    if "\\" in path:
        # ZipInfo normalizes Windows separators when producing local fixtures;
        # emulate an archive received from a different OS on the wire.
        archive = archive.replace(path.replace("\\", "/").encode(), path.encode())
    with pytest.raises(InvalidModelPackage):
        parse_model_package(BytesIO(archive))


def test_rejects_symlinks_duplicate_files_and_missing_manifest():
    for mode in ("symlink", "duplicate", "missing"):
        stream = BytesIO()
        with ZipFile(stream, "w") as archive:
            if mode == "symlink":
                link = ZipInfo("adapter.py")
                link.create_system = 3
                link.external_attr = 0o120777 << 16
                archive.writestr(link, b"../outside")
            elif mode == "duplicate":
                archive.writestr("adapter.py", b"one")
                archive.writestr("adapter.py", b"two")
        with pytest.raises(InvalidModelPackage):
            parse_model_package(stream)


def test_package_validation_names_unsupported_directories_as_plain_text():
    archive = package_bytes(extra={"__pycache__/adapter.py": b"ignored"})

    with pytest.raises(InvalidModelPackage) as rejected:
        parse_model_package(BytesIO(archive))

    assert str(rejected.value) == (
        "请移除 ZIP 中的 .git、__pycache__、.venv、node_modules、logs、datasets 或 training 目录后重新打包上传。"
    )


@pytest.mark.parametrize("field,value", [
    ("inputs", 2), ("inputs", True), ("entrypoint", "../outside:Adapter"),
    ("weights", ["../outside.pth"]), ("configs", ["C:/config.json"]),
    ("class_mapping", [0, 1, 1, 3, 4, 5]), ("tile_size", 257),
    ("overlap", 256), ("resources", {"cpu_cores": 0, "memory_mb": 1024, "gpu_count": 0}),
    ("normalization", {"scale": float("inf"), "offset": 0}),
])
def test_rejects_invalid_inference_contract(field, value):
    with pytest.raises(InvalidModelPackage):
        parse_model_package(BytesIO(package_bytes(valid_manifest(**{field: value}))))


@pytest.mark.parametrize("value", ["1", 3])
def test_manifest_reports_the_expected_input_count_without_echoing_the_rejected_value(value):
    with pytest.raises(InvalidModelPackage) as rejected:
        parse_model_package(BytesIO(package_bytes(valid_manifest(inputs=value))))

    assert str(rejected.value) == "manifest.yml 中的 inputs 必须是整数 1 或 2，请勿加引号。"


def test_allows_explicit_channel_mapping_and_two_input_models():
    mapped = parse_model_package(BytesIO(package_bytes(valid_manifest(class_mapping=[5, 4, 3, 2, 1, 0]))))
    assert mapped.manifest.class_mapping == [5, 4, 3, 2, 1, 0]
    change = parse_model_package(BytesIO(package_bytes(change_manifest())))
    assert change.manifest.inputs == 2


@pytest.mark.parametrize("field,value", [("archive_bytes", 20), ("file_count", 2), ("total_bytes", 100), ("file_bytes", 20), ("compression_ratio", 1), ("manifest_bytes", 20)])
def test_bounds_archive_and_expanded_resources(field, value):
    with pytest.raises(ModelPackageTooLarge):
        parse_model_package(BytesIO(package_bytes()), replace(PackageLimits(), **{field: value}))


def test_size_rejection_identifies_file_and_limit_without_revealing_package_path():
    limits = replace(PackageLimits(), file_bytes=4096)
    archive = package_bytes(extra={"private/subfolder/alignment.py": b"x" * 8192})

    with pytest.raises(ModelPackageTooLarge) as rejected:
        parse_model_package(BytesIO(archive), limits)

    message = str(rejected.value)
    assert "alignment.py" in message
    assert "8192 字节" in message
    assert "4096 字节" in message
    assert "private/subfolder" not in message


@pytest.mark.parametrize("archive_comment", [b"", b"x" * 65535], ids=["without-comment", "max-comment"])
def test_rejects_zip64_directory_override_before_unbounded_directory_read(archive_comment):
    # ZIP64 can override ordinary EOCD lengths without using sentinel values.
    # Oversized entry comments make the true directory exceed the 5 KiB cap.
    rewritten = BytesIO()
    with ZipFile(BytesIO(package_bytes())) as original, ZipFile(rewritten, "w") as archive:
        archive.comment = archive_comment
        for info in original.infolist():
            info.comment = b"x" * 8192
            archive.writestr(info, original.read(info))
    data = rewritten.getvalue()
    position = data.rfind(b"PK\x05\x06")
    end = bytearray(data[position:])
    count = struct.unpack_from("<H", end, 10)[0]
    directory_size, directory_offset = struct.unpack_from("<II", end, 12)
    struct.pack_into("<I", end, 12, 1)
    zip64 = struct.pack("<4sQHHIIQQQQ", b"PK\x06\x06", 44, 45, 45, 0, 0, count, count, directory_size, directory_offset)
    locator = struct.pack("<4sIQI", b"PK\x06\x07", 0, position, 1)

    class TracedArchive(BytesIO):
        def __init__(self, content):
            super().__init__(content)
            self.read_sizes = []

        def read(self, size=-1):
            self.read_sizes.append(size)
            return super().read(size)

    source = TracedArchive(data[:position] + zip64 + locator + end)
    with pytest.raises(InvalidModelPackage, match="ZIP64"):
        parse_model_package(source, replace(PackageLimits(), file_count=5))
    assert directory_size not in source.read_sizes


@pytest.mark.parametrize("content", [b"a: &x [1]\nb: *x", b"version: one\nversion: two", (b"x: [" * 20) + b"0" + b"]" * 20])
def test_rejects_yaml_aliases_duplicate_keys_and_depth(content):
    with pytest.raises(InvalidModelPackage):
        parse_model_package(BytesIO(package_bytes(extra={"manifest.yml": content})))


def test_hashes_cover_every_asset_and_ignore_archive_metadata():
    original = parse_model_package(BytesIO(package_bytes()))
    second = parse_model_package(BytesIO(package_bytes()))
    assert second.package_sha256 == original.package_sha256
    for path, content in {"adapter.py": b"changed", "weights/model.pth": b"new", "config.json": b'{"a":1}', "environment.yml": b"changed"}.items():
        changed = parse_model_package(BytesIO(package_bytes(extra={path: content})))
        assert changed.package_sha256 != original.package_sha256
    changed = parse_model_package(BytesIO(package_bytes(valid_manifest(batch_size=2))))
    assert changed.code_config_sha256 != original.code_config_sha256


@pytest.mark.parametrize("field,reserved", [("weights", "manifest.yml"), ("weights", "environment.yml"), ("configs", "manifest.yml"), ("configs", "environment.yml")])
def test_reserved_metadata_cannot_impersonate_weight_or_config(field, reserved):
    source = BytesIO(package_bytes(valid_manifest(**{field: [reserved]})))
    rewritten = BytesIO()
    omitted = "weights/model.pth" if field == "weights" else "config.json"
    with ZipFile(source) as original, ZipFile(rewritten, "w") as archive:
        for info in original.infolist():
            if info.filename != omitted:
                archive.writestr(info, original.read(info))
    with pytest.raises(InvalidModelPackage):
        parse_model_package(rewritten)


def test_empty_weight_is_rejected_as_an_incomplete_model_asset():
    with pytest.raises(InvalidModelPackage):
        parse_model_package(BytesIO(package_bytes(extra={"weights/model.pth": b""})))
