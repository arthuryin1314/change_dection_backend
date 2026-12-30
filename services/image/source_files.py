from pathlib import Path

from utils.content_hash import ContentChangedError, FileIdentity, resolve_stable_content_sha256


def external_mask_path(raster_path: Path) -> Path:
    return raster_path.with_name(raster_path.name + ".msk")


def optional_mask_identity(mask_path: Path | None, *, follow_symlinks: bool = True) -> FileIdentity | None:
    if mask_path is None:
        return None
    try:
        return FileIdentity.from_path(mask_path, follow_symlinks=follow_symlinks)
    except FileNotFoundError:
        return None


def read_mask_sha256(mask_path: Path | None, expected_identity: FileIdentity | None) -> str | None:
    if mask_path is None or expected_identity is None:
        return None
    digest, read_identity = resolve_stable_content_sha256(mask_path, follow_symlinks=False)
    if read_identity != expected_identity:
        raise ContentChangedError()
    return digest


def source_files_match(
    raster_path: Path, raster_identity: FileIdentity, mask_path: Path | None, mask_identity: FileIdentity | None,
    *, follow_mask_symlinks: bool = True,
) -> bool:
    return (
        optional_mask_identity(mask_path, follow_symlinks=follow_mask_symlinks) == mask_identity
        and FileIdentity.from_path(raster_path) == raster_identity
    )
