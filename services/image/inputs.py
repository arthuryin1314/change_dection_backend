"""Prepare immutable task inputs and recheck them while the image rows are locked."""

import asyncio
from collections.abc import Iterable
from dataclasses import asdict, dataclass
from functools import lru_cache
from pathlib import Path
from time import perf_counter

from sqlalchemy.ext.asyncio import AsyncSession

from crud.image import records
from models.images import Image
from services.image.errors import (
    IMAGE_FILE_UNAVAILABLE_MESSAGE, IMAGE_NOT_FOUND_MESSAGE,
    WorkflowConflictError, WorkflowInputError, WorkflowInputFileMissingError, WorkflowNotFoundError,
)
from services.image.source_files import external_mask_path, optional_mask_identity
from utils.content_hash import ContentChangedError, FileIdentity, resolve_stable_content_sha256


def _changed(image_id: int, *, mask: bool = False) -> WorkflowConflictError:
    source = "影像有效区域掩膜" if mask else "影像原图"
    return WorkflowConflictError(
        f"{source}已更新，请核对最新资料后重新提交任务",
        error_code="INPUT_MASK_CHANGED" if mask else "INPUT_CONTENT_CHANGED", image_id=image_id,
    )


@dataclass(frozen=True)
class _ImageVersion:
    path: str | None
    content_version: str | None
    content_sha256: str | None
    file_identity: dict[str, int] | None
    mask_sha256: str | None
    mask_identity: dict[str, int] | None

    @classmethod
    def from_image(cls, image: Image) -> "_ImageVersion":
        return cls(
            image.img_path, image.content_version, image.content_sha256, image.content_file_identity,
            image.content_mask_sha256, image.content_mask_identity,
        )


@dataclass(frozen=True)
class PreparedInput:
    image_id: int
    path: Path
    sha256: str
    mask_sha256: str | None
    content_version: str | None
    raster_check_ms: float
    mask_check_ms: float
    _version: _ImageVersion
    _raster_identity: FileIdentity
    _mask_path: Path | None
    _mask_identity: FileIdentity | None


@lru_cache(maxsize=512)
def _verified_digest(path: Path, identity: FileIdentity, *, follow_symlinks: bool = True) -> str:
    digest, read_identity = resolve_stable_content_sha256(path, follow_symlinks=follow_symlinks)
    if read_identity != identity:
        raise ContentChangedError()
    return digest


def _prepare_input(
    image_id: int, version: _ImageVersion, include_mask: bool, expected_content_version: str | None,
) -> PreparedInput:
    if not version.path:
        raise WorkflowInputFileMissingError(IMAGE_FILE_UNAVAILABLE_MESSAGE)
    if expected_content_version is not None and expected_content_version != version.content_version:
        raise _changed(image_id)
    started = perf_counter()
    try:
        path = Path(version.path).resolve(strict=True)
        raster_identity = FileIdentity.from_path(path)
        if version.content_sha256 is not None and version.file_identity == asdict(raster_identity):
            sha256 = version.content_sha256
        else:
            sha256 = _verified_digest(path, raster_identity)
        if (
            (version.content_sha256 is not None and sha256 != version.content_sha256)
            or FileIdentity.from_path(path) != raster_identity
        ):
            raise ContentChangedError()
    except ContentChangedError as exc:
        raise _changed(image_id) from exc
    except FileNotFoundError as exc:
        raise WorkflowInputFileMissingError(IMAGE_FILE_UNAVAILABLE_MESSAGE) from exc
    except OSError as exc:
        raise WorkflowInputError(IMAGE_FILE_UNAVAILABLE_MESSAGE) from exc
    raster_check_ms = (perf_counter() - started) * 1000

    started = perf_counter()
    mask_path = external_mask_path(path) if include_mask else None
    mask_sha256 = None
    try:
        mask_identity = optional_mask_identity(mask_path, follow_symlinks=False)
        if mask_path is not None and mask_identity is not None:
            if version.mask_sha256 is not None and version.mask_identity == asdict(mask_identity):
                mask_sha256 = version.mask_sha256
            else:
                mask_sha256 = _verified_digest(mask_path, mask_identity, follow_symlinks=False)
        if optional_mask_identity(mask_path, follow_symlinks=False) != mask_identity:
            raise ContentChangedError()
    except (ContentChangedError, FileNotFoundError) as exc:
        raise _changed(image_id, mask=True) from exc
    except OSError as exc:
        raise WorkflowInputError("系统无法读取影像有效区域掩膜，请联系开发人员") from exc
    mask_check_ms = (perf_counter() - started) * 1000

    content_version = version.content_version
    if include_mask and mask_sha256 != version.mask_sha256:
        if expected_content_version is not None:
            raise _changed(image_id, mask=True)
        content_version = None
    return PreparedInput(
        image_id, path, sha256, mask_sha256, content_version, raster_check_ms, mask_check_ms,
        version, raster_identity, mask_path, mask_identity,
    )


def _prepare_selected_inputs(
    selections: tuple[tuple[int, _ImageVersion, str | None], ...], include_mask: bool,
) -> tuple[PreparedInput, ...]:
    return tuple(_prepare_input(image_id, version, include_mask, expected) for image_id, version, expected in selections)


async def prepare_inputs(
    db: AsyncSession, user_id: int, image_ids: Iterable[int], *, include_mask: bool = True,
    expected_content_versions: Iterable[str | None] | None = None,
) -> tuple[PreparedInput, ...]:
    """Verify originals and masks outside the transaction, preserving selection order."""
    ids = tuple(image_ids)
    images = await records.get_task_images(db, ids, user_id)
    if any(image_id not in images for image_id in ids):
        raise WorkflowNotFoundError(IMAGE_NOT_FOUND_MESSAGE)
    expected = expected_content_versions if expected_content_versions is not None else (None,) * len(ids)
    selections = tuple(
        (image_id, _ImageVersion.from_image(images[image_id]), content_version)
        for image_id, content_version in zip(ids, expected, strict=True)
    )
    await db.rollback()
    return await asyncio.to_thread(_prepare_selected_inputs, selections, include_mask)


async def lock_inputs(
    db: AsyncSession, user_id: int, prepared: tuple[PreparedInput, ...],
) -> tuple[Image, ...]:
    """The caller holds the account lock. Only check metadata and file identity here."""
    ids = tuple(source.image_id for source in prepared)
    images = await records.get_task_images(db, ids, user_id, lock=True)
    if any(image_id not in images for image_id in ids):
        raise WorkflowNotFoundError(IMAGE_NOT_FOUND_MESSAGE)
    for source in prepared:
        version = _ImageVersion.from_image(images[source.image_id])
        if (
            version.path is None or version.path != source._version.path
            or version.content_sha256 != source._version.content_sha256
        ):
            raise _changed(source.image_id)
        if source._mask_path is not None and version.mask_sha256 != source._version.mask_sha256:
            raise _changed(source.image_id, mask=True)
        if version.content_version != source._version.content_version:
            raise _changed(source.image_id)
        try:
            if (
                Path(version.path).resolve(strict=True) != source.path
                or FileIdentity.from_path(source.path) != source._raster_identity
            ):
                raise _changed(source.image_id)
        except OSError as exc:
            raise _changed(source.image_id) from exc
        try:
            if optional_mask_identity(source._mask_path, follow_symlinks=False) != source._mask_identity:
                raise _changed(source.image_id, mask=True)
        except OSError as exc:
            raise _changed(source.image_id, mask=True) from exc
    return tuple(images[source.image_id] for source in prepared)
