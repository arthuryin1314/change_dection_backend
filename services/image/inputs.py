"""Prepare immutable task inputs and recheck them while the image rows are locked."""

import asyncio
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from sqlalchemy.ext.asyncio import AsyncSession

from crud.image import records
from models.images import Image
from services.image.errors import (
    IMAGE_FILE_UNAVAILABLE_MESSAGE, IMAGE_NOT_FOUND_MESSAGE,
    WorkflowConflictError, WorkflowInputError, WorkflowInputFileMissingError, WorkflowNotFoundError,
)
from services.image.source_files import external_mask_path, optional_mask_identity, read_mask_sha256, source_files_match
from utils.content_hash import ContentChangedError, FileIdentity, resolve_stable_content_sha256


_CHANGED = "影像已更新，请核对最新资料后重新提交任务"


@dataclass(frozen=True)
class _ImageVersion:
    path: str | None
    content_sha256: str | None

    @classmethod
    def from_image(cls, image: Image) -> "_ImageVersion":
        return cls(cast(str | None, image.img_path), cast(str | None, image.content_sha256))


@dataclass(frozen=True)
class PreparedInput:
    image_id: int
    path: Path
    sha256: str
    mask_sha256: str | None
    _version: _ImageVersion
    _raster_identity: FileIdentity
    _mask_path: Path | None
    _mask_identity: FileIdentity | None


def _prepare_input(image_id: int, version: _ImageVersion, include_mask: bool) -> PreparedInput:
    if not version.path:
        raise WorkflowInputFileMissingError(IMAGE_FILE_UNAVAILABLE_MESSAGE)
    try:
        path = Path(version.path).resolve(strict=True)
        mask_path = external_mask_path(path) if include_mask else None
        mask_identity = optional_mask_identity(mask_path)
        sha256, raster_identity = resolve_stable_content_sha256(path)
        mask_sha256 = read_mask_sha256(mask_path, mask_identity)
        if not source_files_match(path, raster_identity, mask_path, mask_identity):
            raise ContentChangedError()
    except ContentChangedError as exc:
        raise WorkflowConflictError(_CHANGED) from exc
    except FileNotFoundError as exc:
        raise WorkflowInputFileMissingError(IMAGE_FILE_UNAVAILABLE_MESSAGE) from exc
    except OSError as exc:
        raise WorkflowInputError(IMAGE_FILE_UNAVAILABLE_MESSAGE) from exc
    return PreparedInput(image_id, path, sha256, mask_sha256, version, raster_identity, mask_path, mask_identity)


async def prepare_inputs(
    db: AsyncSession, user_id: int, image_ids: Iterable[int], *, include_mask: bool = False,
) -> tuple[PreparedInput, ...]:
    """Snapshot image metadata and close the read-only transaction before reading pixels."""
    versions: list[tuple[int, _ImageVersion]] = []
    for image_id in image_ids:
        image = await records.get_image_by_id(db, image_id, user_id)
        if image is None:
            raise WorkflowNotFoundError(IMAGE_NOT_FOUND_MESSAGE)
        versions.append((image_id, _ImageVersion.from_image(image)))
    await db.rollback()
    return tuple([
        await asyncio.to_thread(_prepare_input, image_id, version, include_mask)
        for image_id, version in versions
    ])


async def lock_inputs(
    db: AsyncSession, user_id: int, prepared: tuple[PreparedInput, ...],
) -> tuple[Image, ...]:
    """The caller holds the account lock. Only check metadata and file identity here."""
    images: dict[int, Image] = {}
    for image_id in sorted({source.image_id for source in prepared}):
        image = await records.get_image_by_id(db, image_id, user_id, lock=True)
        if image is None:
            raise WorkflowNotFoundError(IMAGE_NOT_FOUND_MESSAGE)
        images[image_id] = image
    for source in prepared:
        version = _ImageVersion.from_image(images[source.image_id])
        if version != source._version or version.path is None:
            raise WorkflowConflictError(_CHANGED)
        try:
            if Path(version.path).resolve(strict=True) != source.path or not source_files_match(
                source.path, source._raster_identity, source._mask_path, source._mask_identity,
            ):
                raise WorkflowConflictError(_CHANGED)
        except OSError as exc:
            raise WorkflowConflictError(_CHANGED) from exc
    return tuple(images[source.image_id] for source in prepared)
