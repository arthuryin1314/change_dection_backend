import hashlib
import logging
import re
from collections.abc import Callable, Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date
from functools import partial
from pathlib import Path
from typing import BinaryIO, cast
from uuid import UUID, uuid4

from rasterio.errors import RasterioIOError

from crud.image import records as crud_images
from crud.resource.cleanup import try_asset_record_lock
from models.images import BoundaryFile, Image
from schemas.image.upload_id import UploadId, parse_upload_id
from services.image import storage, upload_sessions
from services.image.boundary_files import BOUNDARY_FILENAMES
from services.image.errors import (
    IMAGE_NOT_FOUND_MESSAGE, UPLOAD_NOT_FOUND_MESSAGE,
    UploadBusyError, WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError,
)
from services.resource import cleanup, recovery
from services.resource.heavy_tasks import HeavyTaskSlot, heavy_tasks
from utils.content_hash import ContentHash
from utils.gis.geoserver import build_wms_url, publish_geotiff_layer
from utils.gis.raster import MissingRasterCrsError, get_tif_bbox_wgs84, virtual_tif_from_chunks


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class ImageDeletionAssets:
    image_paths: list[str]
    boundary_paths: list[str]
    layer_names: list[str]


def collect_deletion_assets(images: Sequence[Image]) -> ImageDeletionAssets:
    image_paths = [cast(str, image.img_path) for image in images if image.img_path]
    boundary_paths = [
        path
        for image in images
        for boundary in image.boundary_files
        for path in _boundary_paths(boundary).values()
        if path
    ]
    layer_names = [cast(str, image.layer_name) for image in images if image.layer_name]
    cleanup.validate_permanent_asset_paths([*image_paths, *boundary_paths])
    return ImageDeletionAssets(image_paths, boundary_paths, layer_names)


def _safe_name(value: str, field: str) -> str:
    name = re.sub(r'[^0-9A-Za-z._\-\u4e00-\u9fff]+', "_", Path(value).name).strip(" ._")
    if not name:
        raise WorkflowInputError("名称中请至少填写一个汉字、英文字母或数字", field=field)
    return name[:128]


def _safe_prefix(region_code: str, image_name: str) -> str:
    return f"{_safe_name(region_code, 'regionCode')}_{_safe_name(image_name, 'imageName')}"


def _boundary_paths(boundary: BoundaryFile | None) -> dict[str, str | None]:
    return {
        "shp_path": getattr(boundary, "shp_path", None),
        "dbf_path": getattr(boundary, "dbf_path", None),
        "prj_path": getattr(boundary, "prj_path", None),
    }


def _select_boundary(image: Image) -> BoundaryFile | None:
    return min(
        image.boundary_files,
        key=lambda boundary: (not any(_boundary_paths(boundary).values()), boundary.id),
        default=None,
    )


def image_boundary_paths(image: Image) -> dict[str, str | None]:
    return _boundary_paths(_select_boundary(image))


def _validate_boundary_files(
    files: list[tuple[str, BinaryIO]] | None,
    required: bool,
) -> dict[str, BinaryIO]:
    if not files:
        if required:
            raise WorkflowInputError("请选择 .shp、.prj 和 .dbf 边界文件各 1 个", field="boundaryFiles",
                                     missing_items=[f".{suffix}" for suffix in BOUNDARY_FILENAMES])
        return {}
    grouped: dict[str, BinaryIO] = {}
    for filename, stream in files:
        suffix = Path(filename).suffix.lower().removeprefix(".")
        if suffix not in BOUNDARY_FILENAMES or suffix in grouped:
            raise WorkflowInputError("边界文件需各选一份 .shp、.dbf 和 .prj", field="boundaryFiles")
        grouped[suffix] = stream
    if grouped.keys() != BOUNDARY_FILENAMES.keys():
        raise WorkflowInputError("边界文件不完整，请补齐 .shp、.prj 和 .dbf 文件后再提交", field="boundaryFiles",
                                 missing_items=[f".{suffix}" for suffix in BOUNDARY_FILENAMES if suffix not in grouped])
    return grouped


def _save_boundary_files(files: dict[str, BinaryIO], prefix: str, user_id: int) -> tuple[dict[str, str], Path]:
    target_dir = storage.SHAPEFILE_DIR / f"{prefix}_{uuid4().hex}"
    target_dir.mkdir(parents=True, exist_ok=False)
    paths: dict[str, str] = {}
    targets: list[Path] = []
    try:
        for suffix, stream in files.items():
            destination = target_dir / BOUNDARY_FILENAMES[suffix]
            temp = destination.with_suffix(f".{suffix}.tmp")
            targets.extend((destination, temp))
            with temp.open("wb") as output:
                while data := stream.read(1024 * 1024):
                    output.write(data)
            temp.replace(destination)
            paths[f"{suffix}_path"] = str(destination)
        return paths, target_dir
    except Exception:
        cleanup.cleanup_failed_file_write(user_id, boundary_paths=targets)
        raise


def _stream_tif_chunks(meta: dict, chunk_paths: list[Path], output: BinaryIO | None = None) -> str:
    digest = hashlib.md5()
    content_digest = hashlib.sha256()
    size = 0
    for part_path in chunk_paths:
        with part_path.open("rb") as source:
            while data := source.read(1024 * 1024):
                if output is not None:
                    output.write(data)
                digest.update(data)
                content_digest.update(data)
                size += len(data)
    if size != meta["file_size"] or digest.hexdigest() != meta["file_hash"]:
        raise WorkflowInputError("收到的影像和所选文件不一致，请重新选择并上传影像", field="imageFile")
    return content_digest.hexdigest()


def _upload_bbox(tif_source: Path | str) -> list[float]:
    try:
        return get_tif_bbox_wgs84(tif_source)
    except MissingRasterCrsError as exc:
        raise WorkflowInputError("影像缺少坐标系，请补齐坐标系后重新导出 GeoTIFF 上传", field="imageFile") from exc
    except RasterioIOError as exc:
        if isinstance(tif_source, Path):
            # Check that the staged file itself is readable before blaming its format.
            with tif_source.open("rb") as source:
                source.read(1)
        raise WorkflowInputError("影像文件无法打开，请重新导出 GeoTIFF 后上传", field="imageFile") from exc


def _merge_tif(meta: dict, chunk_paths: list[Path]) -> tuple[Path, list[float], ContentHash]:
    final_path = storage.IMAGE_DIR / f"{uuid4().hex}_{_safe_name(meta['file_name'], 'imageFile')}"
    temp_path = final_path.with_suffix(final_path.suffix + ".tmp")
    final_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        with temp_path.open("wb") as output:
            content_sha256 = _stream_tif_chunks(meta, chunk_paths, output)
        temp_path.replace(final_path)
        stat = final_path.stat()
        return (
            final_path,
            _upload_bbox(final_path),
            ContentHash(content_sha256, stat.st_size, stat.st_mtime_ns),
        )
    except Exception:
        cleanup.cleanup_failed_file_write(meta["user_id"], image_paths=(temp_path, final_path))
        raise


def _validate_upload_without_writing(meta: dict, chunk_paths: list[Path]) -> None:
    _safe_name(meta["file_name"], "imageFile")
    _stream_tif_chunks(meta, chunk_paths)
    with virtual_tif_from_chunks(chunk_paths) as tif_source:
        _upload_bbox(tif_source)


def _version_layer_name(region_code: str, image_name: str, image_id: int) -> str:
    return f"{_safe_prefix(region_code, image_name)}_{image_id}_{uuid4().hex}"


async def create_image(
    db,
    user_id: int,
    upload_id: UploadId,
    image_name: str,
    resolution: float,
    parse_date: Callable[[], date],
    satellite: str,
    image_type: str,
    region_code: str,
    boundary_files: list[tuple[str, BinaryIO]],
    *, task_id: UUID | None = None,
):
    boundary_group = _validate_boundary_files(boundary_files, required=True)
    if upload_sessions.load_session(upload_id).get("user_id") != user_id:
        raise WorkflowNotFoundError(UPLOAD_NOT_FOUND_MESSAGE)
    # Authentication and any other lookups finish before waiting for the disk.
    await db.rollback()
    async with heavy_tasks.slot("disk", user_id, task_id) as slot:
        return await slot.complete(_create_image(
            db, user_id, upload_id, image_name, resolution, parse_date,
            satellite, image_type, region_code, boundary_group, slot,
        ))


async def _create_image(
    db, user_id: int, upload_id: UploadId, image_name: str, resolution: float,
    parse_date: Callable[[], date], satellite: str, image_type: str, region_code: str,
    boundary_group: dict[str, BinaryIO], slot: HeavyTaskSlot,
):
    if not await try_asset_record_lock(db, upload_id):
        raise UploadBusyError(upload_id)
    with upload_sessions.lock_upload_session(upload_id):
        meta = upload_sessions.load_session(upload_id)
        meta["upload_id"] = upload_id
        if completed := await upload_sessions.reconcile_upload_result(db, user_id, upload_id, meta, "create"):
            return completed

        tif_path = None
        boundary_dir = None
        boundary_paths = {}
        layer_name = None
        commit_started = False
        try:
            chunk_paths = upload_sessions.require_uploaded_chunks(upload_id, meta["total_chunks"])
            try:
                capture_date = parse_date()
            except ValueError:
                # Keep upload errors ahead of the date error without writing any assets.
                await slot.run_sync(_validate_upload_without_writing, meta, chunk_paths)
                _safe_prefix(region_code, image_name)
                raise
            tif_path, bbox, content_hash = await slot.run_sync(_merge_tif, meta, chunk_paths)
            boundary_paths, boundary_dir = await slot.run_sync(
                _save_boundary_files,
                boundary_group,
                _safe_prefix(region_code, image_name),
                user_id,
            )
            image = await crud_images.create_image(
                db=db,
                user_id=user_id,
                image_name=image_name,
                resolution=resolution,
                capture_date=capture_date,
                satellite=satellite,
                image_type=image_type,
                region_code=region_code,
                img_path=str(tif_path),
                bbox=bbox,
                content_sha256=content_hash.sha256,
                content_sha256_size=content_hash.size,
                content_sha256_mtime_ns=content_hash.mtime_ns,
            )
            await crud_images.create_boundary_files(
                db=db,
                image_id=image.id,
                file_prefix=boundary_dir.name,
                **boundary_paths,
            )
            layer_name = _version_layer_name(region_code, image_name, image.id)
            wms_url = await publish_geotiff_layer(tif_path, layer_name)
            await crud_images.update_image_fields(
                db,
                image,
                {"layer_name": layer_name, "wms_url": wms_url},
            )
            meta.update(
                status="completing",
                operation="create",
                result_image_id=image.id,
                tif_path=str(tif_path),
                boundary_dir=str(boundary_dir),
                layer_name=layer_name,
            )
            await upload_sessions.save_prepared_assets(upload_id, meta)
            commit_started = True
            await db.commit()
        except Exception:
            await _rollback_image_write(
                db, user_id,
                compensation=(tif_path, list(boundary_paths.values()), layer_name) if not commit_started else None,
            )
            raise

        try:
            result = await crud_images.get_image_by_id(db, image.id, user_id) or image
        except Exception:
            result = image
        try:
            if await try_asset_record_lock(db, upload_id):
                meta["status"] = "completed"
                upload_sessions.save_session(upload_id, meta)
        except Exception:
            logger.exception("影像已提交，上传会话待恢复 upload_id=%s", upload_id)
        return result


async def edit_image(
    db,
    user_id: int,
    image_id: int,
    raw_upload_id: str | None,
    image_name: str | None,
    resolution: float | None,
    parse_date: Callable[[], date | None],
    satellite: str | None,
    image_type: str | None,
    region_code: str | None,
    boundary_files: list[tuple[str, BinaryIO]] | None,
    *, task_id: UUID | None = None,
):
    edit = partial(
        _edit_image, db, user_id, image_id, raw_upload_id, image_name, resolution,
        parse_date, satellite, image_type, region_code, boundary_files,
    )
    if not raw_upload_id:
        return await edit()
    await db.rollback()
    async with heavy_tasks.slot("disk", user_id, task_id) as slot:
        return await slot.complete(edit(slot=slot))


async def _edit_image(
    db, user_id: int, image_id: int, raw_upload_id: str | None, image_name: str | None,
    resolution: float | None, parse_date: Callable[[], date | None], satellite: str | None,
    image_type: str | None, region_code: str | None, boundary_files: list[tuple[str, BinaryIO]] | None,
    *, slot: HeavyTaskSlot | None = None,
):
    image = await crud_images.get_image_by_id(db, image_id, user_id, lock=True)
    if not image:
        raise WorkflowNotFoundError("未找到要编辑的影像，请刷新影像列表核对")
    boundary = _select_boundary(image)
    old_boundaries = _boundary_paths(boundary)
    cleanup.validate_permanent_asset_paths([
        path
        for path in [image.img_path, *old_boundaries.values()]
        if path
    ])
    boundary_group = _validate_boundary_files(boundary_files, required=False)
    upload_id = parse_upload_id(raw_upload_id) if raw_upload_id else None
    if upload_id and not await try_asset_record_lock(db, upload_id):
        raise UploadBusyError(upload_id)
    context = upload_sessions.lock_upload_session(upload_id) if upload_id else nullcontext()

    with context:
        meta = None
        if upload_id:
            meta = upload_sessions.load_session(upload_id)
            meta["upload_id"] = upload_id
            if meta.get("user_id") != user_id:
                raise WorkflowNotFoundError(UPLOAD_NOT_FOUND_MESSAGE)
            if completed := await upload_sessions.reconcile_upload_result(db, user_id, upload_id, meta, f"edit:{image_id}"):
                return completed

        old_tif = image.img_path
        old_layer = image.layer_name
        tif_path = None
        boundary_dir = None
        boundary_paths = {}
        new_layer = None
        boundary_cleanup_operation_id = None
        commit_started = False
        try:
            capture_date = parse_date()
            updates = {
                key: value for key, value in {
                    "image_name": image_name,
                    "resolution": resolution,
                    "capture_date": capture_date,
                    "satellite": satellite,
                    "image_type": image_type,
                    "region_code": region_code,
                }.items() if value is not None
            }
            final_name = image_name or image.image_name
            final_region = region_code or image.region_code
            if (boundary_group or upload_id) and not final_region:
                operation = "保存边界文件" if boundary_group else "替换影像文件"
                raise WorkflowInputError(f"请填写区域代码后再{operation}。", field="regionCode")
            if upload_id and meta:
                assert slot is not None
                chunk_paths = upload_sessions.require_uploaded_chunks(upload_id, meta["total_chunks"])
                tif_path, bbox, content_hash = await slot.run_sync(_merge_tif, meta, chunk_paths)
                updates.update(
                    img_path=str(tif_path),
                    bbox=bbox,
                    content_sha256=content_hash.sha256,
                    content_sha256_size=content_hash.size,
                    content_sha256_mtime_ns=content_hash.mtime_ns,
                )
            if boundary_group:
                prefix = _safe_prefix(final_region, final_name)
                if slot is not None:
                    boundary_paths, boundary_dir = await slot.run_sync(_save_boundary_files, boundary_group, prefix, user_id)
                else:
                    boundary_paths, boundary_dir = _save_boundary_files(boundary_group, prefix, user_id)
            if updates:
                await crud_images.update_image_fields(db, image, updates)
            if boundary_paths:
                await crud_images.upsert_boundary_files(
                    db,
                    image,
                    boundary,
                    file_prefix=boundary_dir.name,
                    **boundary_paths,
                )
            if tif_path:
                new_layer = _version_layer_name(final_region, final_name, image.id)
                wms_url = await publish_geotiff_layer(tif_path, new_layer)
                await crud_images.update_image_fields(
                    db,
                    image,
                    {"layer_name": new_layer, "wms_url": wms_url},
                )
            if boundary_paths and not meta:
                boundary_cleanup_operation_id = await cleanup.prepare_locked_cleanup(
                    db, "replacement", user_id, [image_id], [],
                    [path for path in old_boundaries.values() if path], [],
                    list(boundary_paths.values()),
                )
            if upload_id and meta:
                meta.update(
                    status="completing",
                    operation=f"edit:{image_id}",
                    result_image_id=image.id,
                    tif_path=str(tif_path),
                    boundary_dir=str(boundary_dir) if boundary_dir else None,
                    layer_name=new_layer,
                    old_tif_path=old_tif,
                    old_layer_name=old_layer,
                )
                if boundary_paths:
                    meta["old_boundary_paths"] = [path for path in old_boundaries.values() if path]
                await upload_sessions.save_prepared_assets(upload_id, meta)
            commit_started = True
            await db.commit()
        except Exception:
            await _rollback_image_write(
                db, user_id,
                compensation=(tif_path, list(boundary_paths.values()), new_layer) if not commit_started else None,
            )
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
                await upload_sessions.reconcile_upload_result(db, user_id, upload_id, durable_meta, f"edit:{image_id}")
            if boundary_cleanup_operation_id:
                await recovery.recover_operation(db, boundary_cleanup_operation_id)
        except Exception:
            logger.exception("影像已提交，资产清理待恢复 image_id=%s", image_id)

    return result


async def _rollback_image_write(
    db, user_id: int,
    *, compensation: tuple[Path | None, list[str], str | None] | None = None,
) -> None:
    try:
        await db.rollback()
    except Exception:
        logger.exception("影像变更失败后无法关闭数据库事务 user_id=%s", user_id)
    if compensation is not None:
        try:
            await cleanup.compensate_new_assets(user_id, *compensation)
        except Exception:
            logger.exception("未提交的影像资产回收失败 user_id=%s", user_id)


async def delete_image(db, user_id: int, image_id: int) -> bool:
    image = await crud_images.get_image_by_id(db, image_id, user_id, lock=True)
    if not image:
        return False
    assets = collect_deletion_assets([image])
    await crud_images.delete_images(db, [image])
    operation_id = await cleanup.prepare_locked_cleanup(
        db,
        "image_delete",
        user_id,
        [image_id],
        assets.image_paths,
        assets.boundary_paths,
        assets.layer_names,
        [],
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
    return True


def image_layer_info(image) -> dict:
    layer_name = getattr(image, "layer_name", None)
    wms_url = getattr(image, "wms_url", None)
    if layer_name or wms_url:
        return {"layer_name": layer_name, "wms_url": wms_url}
    if not image.region_code or not image.image_name:
        return {"layer_name": None, "wms_url": None}
    layer_name = f"{image.region_code}_{image.image_name}_{image.id}".replace(" ", "_")
    return {"layer_name": layer_name, "wms_url": build_wms_url(layer_name)}


async def get_image(db, user_id: int, image_id: int, expected_sha256: str | None):
    image = await crud_images.get_image_by_id(db, image_id, user_id)
    original_unavailable = "找不到检测时使用的原图版本，无法预览当时的影像。请返回历史记录查看已有结果。"
    if not image:
        raise WorkflowNotFoundError(IMAGE_NOT_FOUND_MESSAGE if expected_sha256 is None else original_unavailable)
    if expected_sha256 is not None and image.content_sha256 != expected_sha256:
        raise WorkflowConflictError(original_unavailable)
    return image
