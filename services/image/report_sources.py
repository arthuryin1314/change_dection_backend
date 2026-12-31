"""Display metadata and content evidence for an original used in a report."""

from dataclasses import asdict
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import TypedDict

import rasterio

from models.images import Image
from schemas.image.resolution import read_resolution
from services.image.source_files import external_mask_path, optional_mask_identity, source_files_match
from utils.content_hash import ContentChangedError, FileIdentity, resolve_stable_content_sha256
from utils.report.images import read_report_rgb
from utils.report.thumbnail_cache import read_thumbnail, save_thumbnail


class ReportOriginal(TypedDict):
    path: str
    sha256: str
    mask_sha256: str | None
    file_identity: dict[str, int] | None
    mask_identity: dict[str, int] | None


def _display_resolution(value: Decimal | None) -> str | None:
    if value is None:
        return None
    formatted = format(value, ".4f").rstrip("0").rstrip(".")
    return "<0.0001" if formatted == "0" else formatted


def image_report_metadata(image: Image | None) -> dict[str, str | None]:
    if image is None:
        return dict.fromkeys(("name", "capture_date", "satellite", "resolution_x", "resolution_y"))
    horizontal, vertical = read_resolution(image.resolution, image.resolution_x, image.resolution_y)
    return {
        "name": image.image_name,
        "capture_date": image.capture_date.isoformat() if image.capture_date is not None else None,
        "satellite": image.satellite,
        "resolution_x": _display_resolution(horizontal),
        "resolution_y": _display_resolution(vertical),
    }


def report_resolution(metadata: dict[str, str | None]) -> str | None:
    horizontal, vertical = metadata["resolution_x"], metadata["resolution_y"]
    if horizontal is None or vertical is None:
        return None
    resolution = horizontal if horizontal == vertical else f"{horizontal} × {vertical}"
    return f"{resolution} 米/像素"


def report_original(image: Image | None, path: str, digest: str, mask_digest: str | None) -> ReportOriginal:
    # Catalog fingerprints are evidence only when they describe the detection's original bytes.
    return {
        "path": path, "sha256": digest, "mask_sha256": mask_digest,
        "file_identity": getattr(image, "content_file_identity", None)
        if getattr(image, "content_sha256", None) == digest else None,
        "mask_identity": getattr(image, "content_mask_identity", None)
        if getattr(image, "content_mask_sha256", None) == mask_digest else None,
    }


def verify_report_original(source: ReportOriginal) -> tuple[Path, FileIdentity, FileIdentity | None]:
    path = Path(source["path"])
    identity = FileIdentity.from_path(path)
    mask = external_mask_path(path)
    mask_identity = optional_mask_identity(mask, follow_symlinks=False)
    identity_data = asdict(identity)
    mask_identity_data = asdict(mask_identity) if mask_identity is not None else None
    if identity_data != source["file_identity"]:
        digest, read_identity = resolve_stable_content_sha256(path)
        if read_identity != identity or digest != source["sha256"]:
            raise ContentChangedError("原始影像内容与本次检测记录不一致")
    if mask_identity is not None and mask_identity_data != source["mask_identity"]:
        digest, read_identity = resolve_stable_content_sha256(mask, follow_symlinks=False)
        if read_identity != mask_identity or digest != source["mask_sha256"]:
            raise ContentChangedError("原始影像掩膜与本次检测记录不一致")
    if (mask_identity is None) != (source["mask_sha256"] is None) or not source_files_match(
        path, identity, mask, mask_identity, follow_mask_symlinks=False,
    ):
        raise ContentChangedError("原始影像或有效范围已改变")
    source["file_identity"], source["mask_identity"] = identity_data, mask_identity_data
    return path, identity, mask_identity


def read_original_thumbnail(
    source: ReportOriginal, directory: Path | None, *, allow_grayscale: bool = False,
) -> tuple[bytes, str | None, int, int]:
    path, identity, mask_identity = verify_report_original(source)
    thumbnail = None
    key = None
    if directory is not None:
        # Bump the display version when RGB band selection, resampling, size or stretch changes.
        key = sha256(f"report-rgb-jpeg-v1:{source['sha256']}:{source['mask_sha256']}:{allow_grayscale}".encode()).hexdigest()
        thumbnail = read_thumbnail(directory, key)
    cache_miss = thumbnail is None
    if thumbnail is None:
        thumbnail = read_report_rgb(path, allow_grayscale=allow_grayscale)
    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"), rasterio.open(path) as raster:
        crs = raster.crs.to_string() if raster.crs is not None else None
        width, height = raster.width, raster.height
    if not source_files_match(path, identity, external_mask_path(path), mask_identity, follow_mask_symlinks=False):
        raise ContentChangedError("原始影像或有效范围在读取缩略图时改变")
    if cache_miss and directory is not None and key is not None:
        save_thumbnail(directory, key, thumbnail)
    return thumbnail, crs, width, height
