import asyncio
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from uuid import uuid4

from rasterio.errors import RasterioIOError
from sqlalchemy.ext.asyncio import AsyncSession

from crud.image import records
from models.images import Image
from services.image import storage
from services.image.source_files import external_mask_path, optional_mask_identity, read_mask_sha256, source_files_match
from services.resource.heavy_tasks import heavy_tasks
from utils.content_hash import ContentChangedError, FileIdentity, resolve_stable_content_sha256
from utils.gis.raster import InvalidRasterGeoreferenceError, MissingRasterCrsError, get_tif_bbox_wgs84


@dataclass(frozen=True)
class VerifiedContent:
    sha256: str
    raster_identity: FileIdentity
    mask_sha256: str | None
    mask_identity: FileIdentity | None

    def fields(self, version: str | None = None) -> dict[str, Any]:
        return {
            "content_version": version or uuid4().hex,
            "content_sha256": self.sha256,
            "content_sha256_size": self.raster_identity.size,
            "content_sha256_mtime_ns": self.raster_identity.mtime_ns,
            "content_file_identity": asdict(self.raster_identity),
            "content_mask_sha256": self.mask_sha256,
            "content_mask_identity": asdict(self.mask_identity) if self.mask_identity is not None else None,
        }


def _managed_path(value: str) -> Path:
    path = Path(value).resolve(strict=True)
    root = storage.IMAGE_DIR.resolve()
    if path == root or not path.is_relative_to(root):
        raise OSError("影像原件不在系统管理目录")
    return path


def capture_content(path: Path, sha256: str, raster_identity: FileIdentity) -> VerifiedContent:
    """Bind an already calculated raster digest to the unchanged raster and current sidecar."""
    mask_path = external_mask_path(path)
    # For the managed original, a sidecar must be a regular sibling.
    mask_identity = optional_mask_identity(mask_path, follow_symlinks=False)
    mask_sha256 = read_mask_sha256(mask_path, mask_identity)
    if not source_files_match(path, raster_identity, mask_path, mask_identity, follow_mask_symlinks=False):
        raise ContentChangedError()
    return VerifiedContent(sha256, raster_identity, mask_sha256, mask_identity)


def current_version(image: Image) -> str | None:
    """Catalog reads recheck file identity without rereading TIFF or mask bytes."""
    if not image.content_version or not image.img_path or not image.content_sha256:
        return None
    try:
        path = _managed_path(str(image.img_path))
        if asdict(FileIdentity.from_stat(path.stat())) != image.content_file_identity:
            return None
        mask_identity = optional_mask_identity(external_mask_path(path), follow_symlinks=False)
        if (asdict(mask_identity) if mask_identity is not None else None) != image.content_mask_identity:
            return None
    except OSError:
        return None
    return str(image.content_version)


def _verify_source(path: Path) -> VerifiedContent | None:
    try:
        identity = FileIdentity.from_stat(path.stat())
        get_tif_bbox_wgs84(path)
        sha256, read_identity = resolve_stable_content_sha256(path)
        if read_identity != identity:
            raise ContentChangedError()
        return capture_content(path, sha256, identity)
    except (OSError, RasterioIOError, InvalidRasterGeoreferenceError, MissingRasterCrsError):
        return None


async def verify_image(db: AsyncSession, image: Image, user_id: int) -> Image | None:
    """Verify one managed source, preserving a known digest and any unchanged content version."""
    if not image.img_path or await asyncio.to_thread(current_version, image) is not None:
        return image
    try:
        path = _managed_path(str(image.img_path))
    except OSError:
        return image

    image_id, saved_path = int(image.id), str(image.img_path)
    # Do not hold a database connection or row lock while reading the full TIFF.
    await db.rollback()
    async with heavy_tasks.slot("disk", user_id) as slot:
        verified = await slot.run_sync(_verify_source, path)
    if verified is None:
        return await records.get_image_by_id(db, image_id, user_id)

    latest = await records.get_image_by_id(db, image_id, user_id, lock=True)
    if latest is None or latest.img_path != saved_path:
        return latest
    if latest.content_sha256 and latest.content_sha256 != verified.sha256:
        return latest
    try:
        if _managed_path(saved_path) != path or not source_files_match(
            path, verified.raster_identity, external_mask_path(path), verified.mask_identity,
            follow_mask_symlinks=False,
        ):
            return latest
    except OSError:
        return latest

    version = latest.content_version if latest.content_mask_sha256 == verified.mask_sha256 else None
    latest = await records.update_image_fields(db, latest, verified.fields(version))
    await db.commit()
    return latest
