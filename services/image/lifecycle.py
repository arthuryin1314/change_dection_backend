import asyncio
import hashlib
import logging
import re
from collections.abc import Callable, Sequence
from concurrent.futures import wait
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date
from functools import partial
from pathlib import Path
from typing import Any, BinaryIO, cast
from uuid import UUID, uuid4

from rasterio.errors import RasterioIOError
from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import keep_user_for_owned_write
from crud.image import records as crud_images
from crud.image.upload_receipts import expire_replacements
from crud.image.suggestions import remember_preferences
from crud.resource.cleanup import try_asset_record_lock
from models.images import Image
from schemas.image.resolution import Resolution, resolution_fields
from schemas.image.upload_id import UploadId, disk_upload_id, parse_upload_id
from services.image import content, map_publications, mutations, storage, upload_receipts, upload_sessions
from services.image.suggestions import resolve_region_name
from services.image.errors import (
    IMAGE_NOT_FOUND_MESSAGE, UPLOAD_NOT_FOUND_MESSAGE,
    UploadBusyError, UploadFileMismatchError, WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError,
)
from services.image.source_metadata import ImageSource, read_image_source
from services.image.upload_receipts import SaveBinding
from services.resource import cleanup, recovery
from services.resource.heavy_tasks import HeavyTaskSlot, heavy_tasks
from utils.content_hash import FileIdentity
from utils.gis.raster import (
    InvalidRasterGeoreferenceError, MissingRasterCrsError, virtual_tif_from_chunks,
)


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ImageDeletionAssets:
    image_paths: list[str]
    layer_names: list[str]


async def collect_deletion_assets(db: AsyncSession, images: Sequence[Image]) -> ImageDeletionAssets:
    image_paths = [cast(str, image.img_path) for image in images if image.img_path]
    layer_names = [cast(str, image.layer_name) for image in images if image.layer_name]
    cleanup.validate_permanent_asset_paths(image_paths)
    retained_paths = await crud_images.legacy_attachment_references(db, set(image_paths))
    return ImageDeletionAssets([path for path in image_paths if path not in retained_paths], layer_names)


def _safe_name(value: str, field: str) -> str:
    name = re.sub(r'[^0-9A-Za-z._\-\u4e00-\u9fff]+', "_", Path(value).name).strip(" ._")
    if not name:
        raise WorkflowInputError("名称中请至少填写一个汉字、英文字母或数字", field=field)
    return name[:128]


def _stream_tif_chunks(
    meta: dict, chunk_paths: list[Path], output: BinaryIO | None = None, digest_slot: HeavyTaskSlot | None = None,
) -> str:
    uses_part_hashes = meta.get("hash_algorithm") == "sha256-parts-v1"
    digest = hashlib.sha256() if uses_part_hashes else hashlib.md5()
    content_digest = hashlib.sha256()
    size = 0
    pending = None
    try:
        for part_path in chunk_paths:
            part_digest = hashlib.sha256() if uses_part_hashes else digest
            with part_path.open("rb") as source:
                while data := source.read(4 * 1024 * 1024):
                    if digest_slot is None:
                        part_digest.update(data)
                    else:
                        # Let one digest update overlap the file write and whole-TIFF digest.
                        if pending is not None:
                            pending.result()
                        pending = digest_slot.submit_sync(part_digest.update, data)
                    if output is not None:
                        output.write(data)
                    content_digest.update(data)
                    size += len(data)
            if pending is not None:
                pending.result()
                pending = None
            if uses_part_hashes:
                digest.update(part_digest.digest())
    finally:
        if pending is not None:
            wait((pending,))
    if size != meta["file_size"] or digest.hexdigest() != meta["file_hash"]:
        raise UploadFileMismatchError()
    return content_digest.hexdigest()


def _read_upload_tif(tif_source: Path | str) -> ImageSource:
    try:
        return read_image_source(tif_source)
    except MissingRasterCrsError as exc:
        raise WorkflowInputError("影像缺少坐标系，请补齐坐标系后重新导出 GeoTIFF 上传", field="imageFile") from exc
    except InvalidRasterGeoreferenceError as exc:
        raise WorkflowInputError(f"{exc}，请检查地理参考后重新导出 GeoTIFF 上传", field="imageFile") from exc
    except RasterioIOError as exc:
        if isinstance(tif_source, Path):
            # Check that the staged file itself is readable before blaming its format.
            with tif_source.open("rb") as source:
                source.read(1)
        raise WorkflowInputError("影像文件无法打开，请重新导出 GeoTIFF 后上传", field="imageFile") from exc


def _merge_tif(
    meta: dict, chunk_paths: list[Path], digest_slot: HeavyTaskSlot | None = None,
) -> tuple[Path, ImageSource, content.VerifiedContent]:
    final_path = storage.IMAGE_DIR / f"{uuid4().hex}_{_safe_name(meta['file_name'], 'imageFile')}"
    temp_path = final_path.with_suffix(final_path.suffix + ".tmp")
    final_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with temp_path.open("wb") as output:
            content_sha256 = _stream_tif_chunks(meta, chunk_paths, output, digest_slot)
        temp_path.replace(final_path)
        identity = FileIdentity.from_path(final_path)
        return (
            final_path,
            _read_upload_tif(final_path),
            content.capture_content(final_path, content_sha256, identity),
        )
    except Exception:
        cleanup.cleanup_failed_file_write(meta["user_id"], image_paths=(temp_path, final_path))
        raise


def _validate_upload_without_writing(meta: dict, chunk_paths: list[Path]) -> None:
    _safe_name(meta["file_name"], "imageFile")
    _stream_tif_chunks(meta, chunk_paths)
    with virtual_tif_from_chunks(chunk_paths) as tif_source:
        _read_upload_tif(tif_source)


async def _merge_uploaded_tif(
    slot: HeavyTaskSlot, meta: dict, chunk_paths: list[Path],
) -> tuple[Path, ImageSource, content.VerifiedContent]:
    async with heavy_tasks.try_shared_cpu_slot() as digest_slot:
        return await slot.run_sync(_merge_tif, meta, chunk_paths, digest_slot)


async def create_image(
    db,
    user_id: int,
    upload_id: UploadId,
    image_name: str,
    resolution: Resolution,
    parse_date: Callable[[], date],
    satellite: str | None,
    image_type: str | None,
    region_code: str | None,
    *, region_version: str | None = None, task_id: UUID | None = None,
):
    receipt = await upload_receipts.resolve_receipt(db, user_id, upload_id)
    binding = None
    if receipt is not None:
        binding = upload_receipts.bind_save(
            receipt, None, image_name, resolution, satellite or None, image_type or None,
            region_code or None, region_version or None,
        )
        if receipt.status == "saved":
            return await upload_receipts.saved_image(db, receipt, binding.fingerprint(parse_date()))
    # Authentication and any other lookups finish before waiting for the disk.
    await db.rollback()
    async with heavy_tasks.slot("disk", user_id, task_id) as slot:
        return await slot.complete(_create_image(
            db, user_id, upload_id, binding, image_name, resolution, parse_date,
            satellite, image_type, region_code, region_version, slot,
        ))


async def _create_image(
    db, user_id: int, public_id: UploadId, binding: SaveBinding | None, image_name: str, resolution: Resolution,
    parse_date: Callable[[], date], satellite: str | None, image_type: str | None, region_code: str | None,
    region_version: str | None, slot: HeavyTaskSlot,
):
    upload_id = binding.storage_id if binding is not None else public_id
    receipt = None
    if binding is not None:
        receipt = await upload_receipts.lock_for_save(db, user_id, binding)
        if receipt.status == "saved":
            return await upload_receipts.saved_image(db, receipt, binding.fingerprint(parse_date()))
    else:
        if not await keep_user_for_owned_write(db, user_id):
            raise WorkflowNotFoundError("未找到当前账号，请重新登录")
        if not await try_asset_record_lock(db, upload_id):
            raise UploadBusyError(public_id)
    with upload_sessions.lock_upload_session(upload_id, public_upload_id=public_id):
        meta = upload_sessions.load_session(upload_id)
        meta["upload_id"] = upload_id
        if receipt is None:
            completed = await upload_sessions.reconcile_upload_result(db, user_id, upload_id, meta, "create")
            if completed is not None:
                return completed
            upload_receipts.require_legacy_open(public_id)

        tif_path = None
        publication = None
        commit_started = False
        try:
            chunk_paths = upload_sessions.require_uploaded_chunks(upload_id, meta["total_chunks"], public_upload_id=public_id)
            try:
                capture_date = parse_date()
            except ValueError:
                # Keep upload errors ahead of the date error without writing any assets.
                await slot.run_sync(_validate_upload_without_writing, meta, chunk_paths)
                raise
            region_name = await resolve_region_name(db, region_code, region_version)
            tif_path, image_source, verified = await _merge_uploaded_tif(slot, meta, chunk_paths)
            image = await crud_images.create_image(
                db=db,
                user_id=user_id,
                image_name=image_name,
                resolution=resolution,
                capture_date=capture_date,
                satellite=satellite or None,
                image_type=image_type or None,
                region_code=region_code or None,
                region_name=region_name,
                img_path=str(tif_path),
                bbox=image_source.bbox,
                content_fields={**verified.fields(), "source_metadata": image_source.source_metadata},
            )
            publication = await map_publications.register(db, user_id, image)
            await remember_preferences(
                db, user_id, satellite, image_type, region_code, official_region=region_name is not None,
            )
            meta.update(
                status="completing",
                operation="create",
                result_image_id=image.id,
                tif_path=str(tif_path),
            )
            await upload_sessions.save_prepared_assets(upload_id, meta)
            if receipt is not None and binding is not None:
                upload_receipts.mark_saved(receipt, image, binding.fingerprint(capture_date))
            commit_started = True
            await db.commit()
        except Exception as exc:
            if receipt is not None and isinstance(exc, UploadFileMismatchError):
                await slot.run_sync(upload_sessions.discard_uploaded_chunks, upload_id)
            await _rollback_image_write(
                db, user_id, compensation=tif_path if not commit_started else None,
            )
            if commit_started and publication is not None:
                map_publications.start(db, user_id, publication)
            raise

        try:
            result = await crud_images.get_image_by_id(db, image.id, user_id) or image
        except Exception:
            result = image
        try:
            if await try_asset_record_lock(db, upload_id):
                meta["status"] = "completed"
                upload_sessions.save_session(upload_id, meta)
                if receipt is not None:
                    await slot.run_sync(upload_sessions.discard_uploaded_chunks, upload_id)
        except Exception:
            logger.exception("影像已提交，上传会话待恢复 upload_id=%s", upload_id)
        map_publications.start(db, user_id, publication)
        return result


async def edit_image(
    db,
    user_id: int,
    image_id: int,
    raw_upload_id: str | None,
    image_name: str | None,
    resolution: Resolution | None,
    parse_date: Callable[[], date | None],
    satellite: str | None,
    image_type: str | None,
    region_code: str | None,
    *, token_version: int, region_version: str | None = None, task_id: UUID | None = None,
):
    binding = None
    if raw_upload_id and (public_id := disk_upload_id(raw_upload_id.strip().lower())):
        receipt = await upload_receipts.find_receipt(db, user_id, public_id)
        if receipt is not None:
            binding = upload_receipts.bind_save(
                receipt, image_id, image_name, resolution, satellite, image_type, region_code, region_version,
            )
            if receipt.status == "saved":
                return await upload_receipts.saved_image(db, receipt, binding.fingerprint(parse_date()))
    edit = partial(
        _edit_image, db, user_id, image_id, raw_upload_id, image_name, resolution,
        parse_date, satellite, image_type, region_code, token_version=token_version, region_version=region_version, binding=binding,
    )
    if not raw_upload_id:
        return await edit()
    await db.rollback()
    async with heavy_tasks.slot("disk", user_id, task_id) as slot:
        return await slot.complete(edit(slot=slot))


async def _edit_image(
    db, user_id: int, image_id: int, raw_upload_id: str | None, image_name: str | None,
    resolution: Resolution | None, parse_date: Callable[[], date | None], satellite: str | None,
    image_type: str | None, region_code: str | None,
    *, token_version: int, region_version: str | None = None, slot: HeavyTaskSlot | None = None, binding: SaveBinding | None = None,
):
    receipt = None
    if binding is not None:
        receipt = await upload_receipts.lock_for_save(db, user_id, binding)
        if receipt.status == "saved":
            return await upload_receipts.saved_image(db, receipt, binding.fingerprint(parse_date()))
    # Match account closure's owner-before-image lock order when inserting an owned preference.
    elif (raw_upload_id or satellite or image_type or region_code) and not await keep_user_for_owned_write(db, user_id):
        raise WorkflowNotFoundError("未找到当前账号，请重新登录")
    image = await crud_images.get_image_by_id(db, image_id, user_id, lock=True)
    if not image:
        raise WorkflowNotFoundError("未找到要编辑的影像，请刷新影像列表核对")
    public_id = parse_upload_id(raw_upload_id) if raw_upload_id else None
    upload_id = binding.storage_id if binding is not None else public_id
    if upload_id and image.img_path:
        cleanup.validate_permanent_asset_paths([cast(str, image.img_path)])
    if upload_id and binding is None and not await try_asset_record_lock(db, upload_id):
        raise UploadBusyError(upload_id)
    context = upload_sessions.lock_upload_session(upload_id, public_upload_id=public_id) if upload_id else nullcontext()

    with context:
        meta = None
        if upload_id:
            meta = upload_sessions.load_session(upload_id)
            meta["upload_id"] = upload_id
            if meta.get("user_id") != user_id or (binding is None and meta.get("has_receipt")):
                raise WorkflowNotFoundError(UPLOAD_NOT_FOUND_MESSAGE)
            if receipt is None:
                completed = await upload_sessions.reconcile_upload_result(db, user_id, upload_id, meta, f"edit:{image_id}")
                if completed is not None:
                    return completed
            await mutations.require_unreferenced_version(
                db, image, meta.get("target_image_version") if receipt is not None else None,
            )

        old_tif = image.img_path
        old_layer = image.layer_name
        tif_path = None
        publication = None
        retired_uploads = []
        commit_started = False
        try:
            capture_date = parse_date()
            updates: dict[str, Any] = {
                key: value for key, value in {
                    "image_name": image_name,
                    "capture_date": capture_date,
                }.items() if value is not None
            }
            for field, value in (("satellite", satellite), ("image_type", image_type), ("region_code", region_code)):
                if value is not None:
                    updates[field] = value or None
            # Older clients resend the current code without its version while editing other fields.
            region_name = image.region_name
            if region_version or (region_code is not None and (region_version == "" or region_code != image.region_code)):
                region_name = await resolve_region_name(db, region_code, region_version)
                updates["region_name"] = region_name
            if resolution is not None:
                updates.update(resolution_fields(resolution))
            if upload_id and meta:
                assert slot is not None
                chunk_paths = upload_sessions.require_uploaded_chunks(
                    upload_id, meta["total_chunks"], public_upload_id=public_id,
                )
                tif_path, image_source, verified = await _merge_uploaded_tif(slot, meta, chunk_paths)
                await mutations.require_current_session(db, user_id, token_version)
                updates.update(
                    img_path=str(tif_path),
                    bbox=image_source.bbox,
                    layer_name=None,
                    wms_url=None,
                    legacy_layer_name=None,
                    source_metadata=image_source.source_metadata,
                    **verified.fields(),
                )
            if updates:
                await crud_images.update_image_fields(db, image, updates)
            if tif_path:
                publication = await map_publications.register(db, user_id, image)
            await remember_preferences(
                db, user_id, satellite, image_type, region_code, official_region=region_name is not None,
            )
            if upload_id and meta:
                meta.update(
                    status="completing",
                    operation=f"edit:{image_id}",
                    result_image_id=image.id,
                    tif_path=str(tif_path),
                    old_tif_path=old_tif,
                    old_layer_name=old_layer,
                )
                await upload_sessions.save_prepared_assets(upload_id, meta)
                if receipt is not None and binding is not None:
                    upload_receipts.mark_saved(receipt, image, binding.fingerprint(capture_date))
                retired_uploads = await expire_replacements(db, user_id, image_id)
            commit_started = True
            await db.commit()
        except Exception as exc:
            if binding is not None and isinstance(exc, UploadFileMismatchError):
                await slot.run_sync(upload_sessions.discard_uploaded_chunks, binding.storage_id)
            await _rollback_image_write(
                db, user_id, compensation=tif_path if not commit_started else None,
            )
            if commit_started and publication is not None:
                map_publications.start(db, user_id, publication, replacement_upload_id=upload_id)
            raise

        try:
            result = await crud_images.get_image_by_id(db, image.id, user_id) or image
        except Exception:
            result = image
        try:
            if meta and upload_id and await try_asset_record_lock(db, upload_id):
                # A concurrent recovery may have already updated the session after commit.
                durable_meta = upload_sessions.load_session(upload_id)
                durable_meta["upload_id"] = upload_id
                if durable_meta["status"] == "completing":
                    durable_meta["status"] = "completed"
                    upload_sessions.save_session(upload_id, durable_meta)
                if receipt is not None:
                    await slot.run_sync(upload_sessions.discard_uploaded_chunks, upload_id)
        except Exception:
            logger.exception("影像已提交，资产清理待恢复 image_id=%s", image_id)

    if publication is not None:
        map_publications.start(db, user_id, publication, replacement_upload_id=upload_id)
        await upload_receipts.cleanup_expired_replacements(db, retired_uploads)
    return result


async def _rollback_image_write(
    db, user_id: int,
    *, compensation: Path | None = None,
) -> None:
    try:
        await db.rollback()
    except Exception:
        logger.exception("影像变更失败后无法关闭数据库事务 user_id=%s", user_id)
    if compensation is not None:
        try:
            await cleanup.compensate_new_assets(user_id, compensation, None)
        except Exception:
            logger.exception("未提交的影像资产回收失败 user_id=%s", user_id)


async def delete_image(db, user_id: int, image_id: int, image_version: str | None, *, token_version: int) -> bool:
    if not await keep_user_for_owned_write(db, user_id):
        return False
    image = await crud_images.get_image_by_id(db, image_id, user_id, lock=True)
    if not image:
        return False
    await mutations.require_unreferenced_version(db, image, image_version)
    assets = await collect_deletion_assets(db, [image])
    await mutations.require_current_session(db, user_id, token_version)
    retired_uploads = await expire_replacements(db, user_id, image_id)
    await crud_images.delete_images(db, [image])
    operation_id = await cleanup.prepare_locked_cleanup(
        db,
        "image_delete",
        user_id,
        [image_id],
        assets.image_paths,
        assets.layer_names,
    )
    try:
        await db.commit()
    except Exception:
        await _rollback_image_write(db, user_id)
        raise
    try:
        await recovery.recover_operation(db, operation_id)
    except Exception:
        logger.exception("影像已删除，资产清理待恢复 operation_id=%s", operation_id)
    await upload_receipts.cleanup_expired_replacements(db, retired_uploads)
    return True


async def get_image(db, user_id: int, image_id: int, expected_sha256: str | None):
    image = await crud_images.get_image_by_id(db, image_id, user_id)
    original_unavailable = "找不到检测时使用的原图版本，无法预览当时的影像。请返回历史记录查看已有结果。"
    if not image:
        raise WorkflowNotFoundError(IMAGE_NOT_FOUND_MESSAGE if expected_sha256 is None else original_unavailable)
    if expected_sha256 is not None and image.content_sha256 not in (None, expected_sha256):
        raise WorkflowConflictError(original_unavailable)
    image = await content.verify_image(db, image, user_id)
    if not image:
        raise WorkflowNotFoundError(IMAGE_NOT_FOUND_MESSAGE if expected_sha256 is None else original_unavailable)
    if expected_sha256 is not None and (
        image.content_sha256 != expected_sha256 or await asyncio.to_thread(content.current_version, image) is None
    ):
        raise WorkflowConflictError(original_unavailable)
    return image
