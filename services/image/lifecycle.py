import hashlib
import logging
import re
from contextlib import nullcontext
from dataclasses import dataclass
from datetime import date
from pathlib import Path
from typing import BinaryIO, cast
from uuid import uuid4

from crud.image import records as crud_images
from crud.resource.cleanup import try_asset_record_lock
from models.images import BoundaryFile, Image
from services.image import upload_sessions
from services.image.errors import WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError
from services.resource import cleanup, recovery
from utils.content_hash import ContentHash
from utils.gis.geoserver import (
    GEOSERVER_URL,
    GEOSERVER_WORKSPACE,
    get_tif_bbox_wgs84,
    publish_geotiff_layer,
    virtual_tif_from_chunks,
)


logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class PreparedUserImageDeletion:
    operation_id: str
    deleted_count: int


def _safe_name(value: str) -> str:
    name = re.sub(r'[^0-9A-Za-z._\-\u4e00-\u9fff]+', "_", Path(value).name).strip(" ._")
    if not name:
        raise WorkflowInputError("文件名非法")
    return name[:128]


def _safe_prefix(region_code: str, image_name: str) -> str:
    return f"{_safe_name(region_code)}_{_safe_name(image_name)}"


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
            raise WorkflowInputError("boundaryFiles 必须包含 shp/dbf/prj")
        return {}
    grouped: dict[str, BinaryIO] = {}
    for filename, stream in files:
        suffix = Path(filename).suffix.lower().removeprefix(".")
        if suffix not in {"shp", "dbf", "prj"} or suffix in grouped:
            raise WorkflowInputError("boundaryFiles 必须包含唯一的 shp/dbf/prj")
        grouped[suffix] = stream
    if set(grouped) != {"shp", "dbf", "prj"}:
        raise WorkflowInputError("boundaryFiles 必须包含完整 shp/dbf/prj")
    return grouped


def _save_boundary_files(files: dict[str, BinaryIO], prefix: str, user_id: int) -> tuple[dict[str, str], Path]:
    target_dir = cleanup.SHAPEFILE_DIR / f"{prefix}_{uuid4().hex}"
    target_dir.mkdir(parents=True, exist_ok=False)
    paths: dict[str, str] = {}
    targets: list[Path] = []
    try:
        for suffix, stream in files.items():
            destination = target_dir / f"boundary.{suffix}"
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
        raise WorkflowInputError("上传文件 MD5 或大小校验失败")
    return content_digest.hexdigest()


def _merge_tif(meta: dict, chunk_paths: list[Path]) -> tuple[Path, list[float], ContentHash]:
    final_path = cleanup.IMAGE_DIR / f"{uuid4().hex}_{_safe_name(meta['file_name'])}"
    temp_path = final_path.with_suffix(final_path.suffix + ".tmp")
    try:
        with temp_path.open("wb") as output:
            content_sha256 = _stream_tif_chunks(meta, chunk_paths, output)
        temp_path.replace(final_path)
        stat = final_path.stat()
        return (
            final_path,
            get_tif_bbox_wgs84(final_path),
            ContentHash(content_sha256, stat.st_size, stat.st_mtime_ns),
        )
    except Exception:
        cleanup.cleanup_failed_file_write(meta["user_id"], image_paths=(temp_path, final_path))
        raise


def _version_layer_name(region_code: str, image_name: str, image_id: int) -> str:
    return f"{_safe_prefix(region_code, image_name)}_{image_id}_{uuid4().hex}"


async def create_image(
    db,
    user_id: int,
    upload_id: str,
    image_name: str,
    resolution: float,
    capture_date: date | ValueError,
    satellite: str,
    image_type: str,
    region_code: str,
    boundary_files: list[tuple[str, BinaryIO]],
):
    upload_id = upload_sessions.session_dir(upload_id).name
    boundary_group = _validate_boundary_files(boundary_files, required=True)
    if upload_sessions.load_session(upload_id).get("user_id") != user_id:
        raise WorkflowNotFoundError("上传会话不存在")
    if not await try_asset_record_lock(db, upload_id):
        raise WorkflowConflictError("上传会话正在处理")
    with upload_sessions.lock_upload_session(upload_id):
        meta = upload_sessions.load_session(upload_id)
        meta["upload_id"] = upload_id
        if completed := await recovery.reconcile_upload_result(db, user_id, meta, "create"):
            return completed

        tif_path = None
        boundary_dir = None
        boundary_paths = {}
        layer_name = None
        commit_started = False
        try:
            chunk_paths = upload_sessions.require_uploaded_chunks(upload_id, meta["total_chunks"])
            if isinstance(capture_date, ValueError):
                # Keep upload errors ahead of the date error without writing any assets.
                _safe_name(meta["file_name"])
                _stream_tif_chunks(meta, chunk_paths)
                with virtual_tif_from_chunks(chunk_paths) as tif_source:
                    get_tif_bbox_wgs84(tif_source)
                _safe_prefix(region_code, image_name)
                raise capture_date
            tif_path, bbox, content_hash = _merge_tif(meta, chunk_paths)
            boundary_paths, boundary_dir = _save_boundary_files(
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
            upload_sessions.save_session(upload_id, meta)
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
    upload_id: str | None,
    image_name: str | None,
    resolution: float | None,
    capture_date: date | ValueError | None,
    satellite: str | None,
    image_type: str | None,
    region_code: str | None,
    boundary_files: list[tuple[str, BinaryIO]] | None,
):
    image = await crud_images.get_image_by_id(db, image_id, user_id, lock=True)
    if not image:
        raise WorkflowNotFoundError("影像不存在")
    boundary = _select_boundary(image)
    old_boundaries = _boundary_paths(boundary)
    cleanup.validate_permanent_asset_paths([
        path
        for path in [image.img_path, *old_boundaries.values()]
        if path
    ])
    boundary_group = _validate_boundary_files(boundary_files, required=False)
    normalized_upload_id = upload_sessions.session_dir(upload_id).name if upload_id else None
    if normalized_upload_id and not await try_asset_record_lock(db, normalized_upload_id):
        raise WorkflowConflictError("上传会话正在处理")
    context = upload_sessions.lock_upload_session(normalized_upload_id) if normalized_upload_id else nullcontext()

    with context:
        meta = None
        if normalized_upload_id:
            meta = upload_sessions.load_session(normalized_upload_id)
            meta["upload_id"] = normalized_upload_id
            if meta.get("user_id") != user_id:
                raise WorkflowNotFoundError("上传会话不存在")
            if completed := await recovery.reconcile_upload_result(db, user_id, meta, f"edit:{image_id}"):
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
            if isinstance(capture_date, ValueError):
                raise capture_date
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
            if meta:
                upload_id = meta["upload_id"]
                chunk_paths = upload_sessions.require_uploaded_chunks(upload_id, meta["total_chunks"])
                tif_path, bbox, content_hash = _merge_tif(meta, chunk_paths)
                updates.update(
                    img_path=str(tif_path),
                    bbox=bbox,
                    content_sha256=content_hash.sha256,
                    content_sha256_size=content_hash.size,
                    content_sha256_mtime_ns=content_hash.mtime_ns,
                )
            if boundary_group:
                boundary_paths, boundary_dir = _save_boundary_files(
                    boundary_group,
                    _safe_prefix(final_region, final_name),
                    user_id,
                )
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
                operation_id = uuid4().hex
                if not await try_asset_record_lock(db, operation_id):
                    raise WorkflowConflictError("影像资产正在处理")
                boundary_cleanup_operation_id = cleanup.prepare_cleanup(
                    "replacement", user_id, [image_id], [],
                    [path for path in old_boundaries.values() if path], [],
                    list(boundary_paths.values()), operation_id=operation_id,
                )
            if meta:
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
                upload_sessions.save_session(meta["upload_id"], meta)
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
            if meta and normalized_upload_id and await try_asset_record_lock(db, normalized_upload_id):
                # A concurrent recovery may have already updated the session after commit.
                durable_meta = upload_sessions.load_session(normalized_upload_id)
                durable_meta["upload_id"] = normalized_upload_id
                if durable_meta["status"] == "completing":
                    durable_meta["status"] = "completed"
                    upload_sessions.save_session(normalized_upload_id, durable_meta)
                await recovery.reconcile_upload_result(db, user_id, durable_meta, f"edit:{image_id}")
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
    img_path = cast(str | None, image.img_path)
    image_paths = [img_path] if img_path else []
    boundary_paths = [
        path
        for boundary in image.boundary_files
        for path in _boundary_paths(boundary).values()
        if path
    ]
    cleanup.validate_permanent_asset_paths([*boundary_paths, *image_paths])
    layer_name = cast(str | None, image.layer_name)
    await crud_images.delete_image(db, image)
    operation_id = uuid4().hex
    if not await try_asset_record_lock(db, operation_id):
        raise WorkflowConflictError("影像资产正在处理")
    operation_id = cleanup.prepare_cleanup(
        "image_delete",
        user_id,
        [image_id],
        image_paths,
        boundary_paths,
        [layer_name] if layer_name else [],
        [],
        operation_id=operation_id,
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


async def prepare_user_image_deletion(
    db,
    user_id: int,
    *,
    binary_result_ids: tuple[str, ...] = (),
) -> PreparedUserImageDeletion:
    deleted = await crud_images.delete_images_by_user_with_files(db, user_id)
    cleanup.validate_permanent_asset_paths([
        *deleted["img_paths"],
        *deleted["boundary_paths"],
    ])
    operation_id = cleanup.prepare_cleanup(
        "user_image_delete",
        user_id,
        deleted["image_ids"],
        deleted["img_paths"],
        deleted["boundary_paths"],
        deleted["layer_names"],
        [],
        binary_result_ids=binary_result_ids,
    )
    return PreparedUserImageDeletion(operation_id, deleted["deleted_count"])


def image_layer_info(image) -> dict:
    layer_name = getattr(image, "layer_name", None)
    wms_url = getattr(image, "wms_url", None)
    if layer_name or wms_url:
        return {"layer_name": layer_name, "wms_url": wms_url}
    if not image.region_code or not image.image_name:
        return {"layer_name": None, "wms_url": None}
    layer_name = f"{image.region_code}_{image.image_name}_{image.id}".replace(" ", "_")
    return {
        "layer_name": layer_name,
        "wms_url": (
            f"{GEOSERVER_URL}/{GEOSERVER_WORKSPACE}/wms"
            f"?service=WMS&version=1.1.0&request=GetMap"
            f"&layers={GEOSERVER_WORKSPACE}:{layer_name}&format=image/png"
        ),
    }


async def get_image(db, user_id: int, image_id: int, expected_sha256: str | None):
    image = await crud_images.get_image_by_id(db, image_id, user_id)
    if not image:
        raise WorkflowNotFoundError("影像不存在")
    if expected_sha256 is not None and image.content_sha256 != expected_sha256:
        raise WorkflowConflictError("历史影像版本已不可用")
    return image
