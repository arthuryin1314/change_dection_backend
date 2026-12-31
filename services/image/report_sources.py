"""Display metadata and content evidence for an original used in a report."""

from dataclasses import asdict, dataclass
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from typing import NotRequired, TypedDict, cast

import rasterio

from models.images import Image
from schemas.image.resolution import read_resolution
from services.image.source_files import external_mask_path, optional_mask_identity, source_files_match
from utils.content_hash import ContentChangedError, FileIdentity, resolve_stable_content_sha256
from utils.report.images import read_report_rgb
from utils.report.thumbnail_cache import ThumbnailCache, read_thumbnail, save_thumbnail


class ReportOriginal(TypedDict):
    image_id: NotRequired[int]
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
    # SQLAlchemy exposes values for the legacy Column declarations on loaded Image instances.
    return {
        "name": cast(str, image.image_name),
        "capture_date": image.capture_date.isoformat() if image.capture_date is not None else None,
        "satellite": cast(str | None, image.satellite),
        "resolution_x": _display_resolution(horizontal),
        "resolution_y": _display_resolution(vertical),
    }


def report_resolution(metadata: dict[str, str | None]) -> str | None:
    horizontal, vertical = metadata["resolution_x"], metadata["resolution_y"]
    if horizontal is None or vertical is None:
        return None
    resolution = horizontal if horizontal == vertical else f"{horizontal} × {vertical}"
    return f"{resolution} 米/像素"


def report_original(
    image: Image | None, path: str, digest: str, mask_digest: str | None, *, image_id: int | None = None,
) -> ReportOriginal:
    # Catalog fingerprints are evidence only when they describe the detection's original bytes.
    original: ReportOriginal = {
        "path": path, "sha256": digest, "mask_sha256": mask_digest,
        "file_identity": getattr(image, "content_file_identity", None)
        if getattr(image, "content_sha256", None) == digest else None,
        "mask_identity": getattr(image, "content_mask_identity", None)
        if getattr(image, "content_mask_sha256", None) == mask_digest else None,
    }
    if image_id is not None:
        original["image_id"] = image_id
    return original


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


@dataclass(frozen=True)
class _ThumbnailSource:
    path: Path
    identity: FileIdentity
    mask_identity: FileIdentity | None
    grayscale: bool
    crs: str | None
    width: int
    height: int

    def check_unchanged(self) -> None:
        if not source_files_match(self.path, self.identity, external_mask_path(self.path), self.mask_identity,
                                  follow_mask_symlinks=False):
            raise ContentChangedError("原始影像或有效范围在读取缩略图时改变")

    def render(self) -> bytes:
        photo = read_report_rgb(self.path, allow_grayscale=self.grayscale)
        self.check_unchanged()
        return photo


def _thumbnail_source(source: ReportOriginal, allow_grayscale: bool) -> _ThumbnailSource:
    path, identity, mask_identity = verify_report_original(source)
    with rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"), rasterio.open(path) as raster:
        if raster.count == 0:
            raise ValueError("原始影像没有可读波段")
        grayscale = raster.count < 3
        if grayscale and not allow_grayscale:
            raise ValueError("原始影像少于三个波段")
        crs = raster.crs.to_string() if raster.crs is not None else None
        return _ThumbnailSource(path, identity, mask_identity, grayscale, crs, raster.width, raster.height)


def _thumbnail_key(digest: str, mask_digest: str | None, grayscale: bool) -> str:
    # Band selection, resampling, output size and stretch are part of the display version.
    return sha256(f"report-rgb-jpeg-v1:{digest}:{mask_digest}:{grayscale}".encode()).hexdigest()


def original_thumbnail_version_keys(sha256: str, mask_sha256: str | None) -> set[str]:
    return {_thumbnail_key(sha256, mask_sha256, grayscale) for grayscale in (False, True)}


def prepare_original_thumbnail(image: Image, cache: ThumbnailCache) -> str | None:
    if image.img_path is None or image.content_sha256 is None:
        return None
    source = report_original(image, image.img_path, image.content_sha256, image.content_mask_sha256, image_id=image.id)
    original = _thumbnail_source(source, allow_grayscale=True)
    key = _thumbnail_key(source["sha256"], source["mask_sha256"], original.grayscale)
    prepared = cache.prepare("original", image.id, key, original.render)
    original.check_unchanged()
    return key if prepared else None


def read_original_thumbnail(
    source: ReportOriginal, directory: Path | None, *, allow_grayscale: bool = False,
    thumbnail_cache: ThumbnailCache | None = None,
) -> tuple[bytes, str | None, int, int]:
    original = _thumbnail_source(source, allow_grayscale)
    image_id = source.get("image_id")
    photo: bytes | None
    if thumbnail_cache is not None and image_id is not None:
        key = _thumbnail_key(source["sha256"], source["mask_sha256"], original.grayscale)
        photo = thumbnail_cache.render("original", image_id, key, original.render)
    elif directory is not None:
        # A snapshot accepted before source-scoped caching can still use its history directory.
        key = _thumbnail_key(source["sha256"], source["mask_sha256"], allow_grayscale)
        photo = read_thumbnail(directory, key)
        if photo is None:
            photo = original.render()
            save_thumbnail(directory, key, photo)
    else:
        photo = original.render()
    original.check_unchanged()
    return photo, original.crs, original.width, original.height
