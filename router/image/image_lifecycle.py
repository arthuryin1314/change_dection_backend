import asyncio
import hashlib
import json
import logging
import re
import shutil
import time
from collections.abc import Sequence
from contextlib import nullcontext
from dataclasses import dataclass
from pathlib import Path
from typing import BinaryIO, cast
from uuid import uuid4

from sqlalchemy import func, select

from crud import images as crud_images
from crud.accounts.users import get_user_by_id
from models.binary_change_results import BinaryChangeResult
from router.image import upload_sessions
from router.image.upload_sessions import (
    CHUNKS_DIR_NAME,
    REPLACED_ASSET_FIELDS,
    WorkflowConflictError,
    WorkflowInputError,
    WorkflowNotFoundError,
    list_uploaded_chunks as _list_uploaded_chunks,
    load_session as _load_meta,
    lock_upload_session as _session_lock,
    save_session as _save_meta,
    session_dir as _session_dir,
)
from services.binary_artifacts import binary_storage_root
from utils.date_parser import parse_capture_date
from utils.content_hash import ContentHash
from utils.gis.geoserver import delete_geotiff_layer, get_tif_bbox_wgs84, publish_geotiff_layer


UPLOAD_DIR = Path("uploads")
IMAGE_DIR = UPLOAD_DIR / "images"
SHAPEFILE_DIR = UPLOAD_DIR / "shapefiles"
OPERATION_DIR = UPLOAD_DIR / "operations"
ASSET_CLEANUP_INTERVAL_SECONDS = 60 * 60
_OPERATION_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
_asset_cleanup_task: asyncio.Task | None = None
logger = logging.getLogger(__name__)


for directory in (IMAGE_DIR, SHAPEFILE_DIR, OPERATION_DIR):
    directory.mkdir(parents=True, exist_ok=True)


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


def _remove_path(path: str | Path | None) -> bool:
    if not path:
        return True
    return _remove_permanent_asset(str(path))


def _boundary_paths(image) -> dict[str, str | None]:
    boundary = (getattr(image, "boundary_files", None) or [None])[0]
    return {
        "shp_path": getattr(boundary, "shp_path", None),
        "dbf_path": getattr(boundary, "dbf_path", None),
        "prj_path": getattr(boundary, "prj_path", None),
    }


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
    target_dir = SHAPEFILE_DIR / f"{prefix}_{uuid4().hex}"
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
        _cleanup_failed_file_write(user_id, boundary_paths=targets)
        raise


def _merge_tif(upload_id: str, meta: dict) -> tuple[Path, list[float], ContentHash]:
    required = list(range(meta["total_chunks"]))
    if _list_uploaded_chunks(upload_id) != required:
        raise WorkflowInputError("上传分片不完整")

    final_path = IMAGE_DIR / f"{uuid4().hex}_{_safe_name(meta['file_name'])}"
    temp_path = final_path.with_suffix(final_path.suffix + ".tmp")
    digest = hashlib.md5()
    content_digest = hashlib.sha256()
    size = 0
    try:
        with temp_path.open("wb") as output:
            for index in required:
                part_path = _session_dir(upload_id) / CHUNKS_DIR_NAME / f"{index}.part"
                with part_path.open("rb") as source:
                    while data := source.read(1024 * 1024):
                        output.write(data)
                        digest.update(data)
                        content_digest.update(data)
                        size += len(data)
        if size != meta["file_size"] or digest.hexdigest() != meta["file_hash"]:
            raise WorkflowInputError("上传文件 MD5 或大小校验失败")
        temp_path.replace(final_path)
        stat = final_path.stat()
        return (
            final_path,
            get_tif_bbox_wgs84(final_path),
            ContentHash(content_digest.hexdigest(), stat.st_size, stat.st_mtime_ns),
        )
    except Exception:
        _cleanup_failed_file_write(meta["user_id"], image_paths=(temp_path, final_path))
        raise


def _version_layer_name(region_code: str, image_name: str, image_id: int) -> str:
    return f"{_safe_prefix(region_code, image_name)}_{image_id}_{uuid4().hex}"


async def _try_asset_record_lock(db, record_id: str) -> bool:
    # The lock is released by PostgreSQL only after the writing transaction ends.
    return bool(await db.scalar(select(func.pg_try_advisory_xact_lock(
        func.hashtextextended(f"image-asset:{record_id}", 0),
    ))))


async def _cleanup_unreferenced_assets(
    db, paths: list[str], layers: list[str],
) -> tuple[list[str], list[str]]:
    referenced_paths, referenced_layers = await crud_images.referenced_assets(db, set(paths), set(layers))
    pending_paths = [path for path in dict.fromkeys(paths) if path not in referenced_paths and not _remove_path(path)]
    pending_layers = []
    for layer in dict.fromkeys(layers):
        if layer in referenced_layers:
            continue
        try:
            await delete_geotiff_layer(layer)
        except Exception:
            pending_layers.append(layer)
    return pending_paths, pending_layers


async def _completed_image(db, user_id: int, meta: dict, operation: str):
    status = meta.get("status")
    if status not in {"prepared", "completing", "completed"}:
        return None
    if meta.get("operation") != operation:
        raise WorkflowConflictError("上传会话已用于其他操作")
    image_id = meta.get("result_image_id")
    if image_id is None:
        raise WorkflowConflictError("上传会话的提交结果待核实")
    image = await crud_images.get_image_by_id(db, image_id, user_id)
    expected_tif = meta.get("tif_path")
    old_tif = meta.get("old_tif_path")
    superseded = False
    current_tif = cast(str | None, image.img_path) if image else None
    if image and expected_tif and current_tif != expected_tif:
        # An edit can resume when the original TIFF is still current. A later version
        # must keep this upload's result identity so a retry cannot publish it again.
        superseded = operation == "create" or "old_tif_path" not in meta or current_tif != old_tif
        image = None

    old_layer = meta.get("old_layer_name")
    old_boundaries = meta.get("old_boundary_paths", [])
    paths = [*old_boundaries, *([old_tif] if old_tif else [])]
    layers = [old_layer] if old_layer else []
    pending_result = not image and status != "completed"
    if pending_result:
        if expected_tif:
            paths.append(expected_tif)
        if boundary_dir := meta.get("boundary_dir"):
            directory = Path(boundary_dir)
            resolved = directory.resolve()
            root = SHAPEFILE_DIR.resolve()
            if resolved == root or not resolved.is_relative_to(root):
                raise WorkflowConflictError("上传会话的边界目录超出允许的清理范围")
            paths.extend(str(directory / f"boundary.{suffix}") for suffix in ("shp", "dbf", "prj"))
        if layer := meta.get("layer_name"):
            layers.append(layer)

    pending_paths, pending_layers = await _cleanup_unreferenced_assets(db, paths, layers)
    if pending_result:
        if pending_paths or pending_layers:
            raise WorkflowConflictError("上传会话正在回收未生效的资产")
        for field in ("boundary_dir", "layer_name", *REPLACED_ASSET_FIELDS):
            meta.pop(field, None)
        if superseded:
            meta["status"] = "completed"
        else:
            for field in ("operation", "result_image_id", "tif_path"):
                meta.pop(field, None)
            meta["status"] = "uploading"
    else:
        for field in REPLACED_ASSET_FIELDS:
            meta.pop(field, None)
        if old_tif in pending_paths:
            meta["old_tif_path"] = old_tif
        if pending_boundaries := [path for path in old_boundaries if path in pending_paths]:
            meta["old_boundary_paths"] = pending_boundaries
        if old_layer in pending_layers:
            meta["old_layer_name"] = old_layer
        meta["status"] = "completed"
    _save_meta(meta["upload_id"], meta)
    if not image and meta["status"] == "completed":
        raise WorkflowConflictError("上传会话结果已不存在")
    return image


async def create_image(
    db,
    user_id: int,
    upload_id: str,
    image_name: str,
    resolution: float,
    capture_date: str,
    satellite: str,
    image_type: str,
    region_code: str,
    boundary_files: list[tuple[str, BinaryIO]],
):
    upload_id = _session_dir(upload_id).name
    boundary_group = _validate_boundary_files(boundary_files, required=True)
    if _load_meta(upload_id).get("user_id") != user_id:
        raise WorkflowNotFoundError("上传会话不存在")
    if not await _try_asset_record_lock(db, upload_id):
        raise WorkflowConflictError("上传会话正在处理")
    with _session_lock(upload_id):
        meta = _load_meta(upload_id)
        meta["upload_id"] = upload_id
        if completed := await _completed_image(db, user_id, meta, "create"):
            return completed

        tif_path = None
        boundary_dir = None
        boundary_paths = {}
        layer_name = None
        commit_started = False
        try:
            tif_path, bbox, content_hash = _merge_tif(upload_id, meta)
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
                capture_date=parse_capture_date(capture_date),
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
            _save_meta(upload_id, meta)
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
            if await _try_asset_record_lock(db, upload_id):
                meta["status"] = "completed"
                _save_meta(upload_id, meta)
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
    capture_date: str | None,
    satellite: str | None,
    image_type: str | None,
    region_code: str | None,
    boundary_files: list[tuple[str, BinaryIO]] | None,
):
    image = await crud_images.get_image_by_id(db, image_id, user_id, lock=True)
    if not image:
        raise WorkflowNotFoundError("影像不存在")
    old_boundaries = _boundary_paths(image)
    _validate_permanent_asset_paths([
        path
        for path in [image.img_path, *old_boundaries.values()]
        if path
    ])
    boundary_group = _validate_boundary_files(boundary_files, required=False)
    normalized_upload_id = _session_dir(upload_id).name if upload_id else None
    if normalized_upload_id and not await _try_asset_record_lock(db, normalized_upload_id):
        raise WorkflowConflictError("上传会话正在处理")
    context = _session_lock(normalized_upload_id) if normalized_upload_id else nullcontext()

    with context:
        meta = None
        if normalized_upload_id:
            meta = _load_meta(normalized_upload_id)
            meta["upload_id"] = normalized_upload_id
            if meta.get("user_id") != user_id:
                raise WorkflowNotFoundError("上传会话不存在")
            if completed := await _completed_image(db, user_id, meta, f"edit:{image_id}"):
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
            updates = {
                key: value for key, value in {
                    "image_name": image_name,
                    "resolution": resolution,
                    "capture_date": parse_capture_date(capture_date) if capture_date else None,
                    "satellite": satellite,
                    "image_type": image_type,
                    "region_code": region_code,
                }.items() if value is not None
            }
            final_name = image_name or image.image_name
            final_region = region_code or image.region_code
            if meta:
                tif_path, bbox, content_hash = _merge_tif(normalized_upload_id, meta)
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
                if not await _try_asset_record_lock(db, operation_id):
                    raise WorkflowConflictError("影像资产正在处理")
                boundary_cleanup_operation_id = _prepare_cleanup(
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
                _save_meta(meta["upload_id"], meta)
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
            if meta and normalized_upload_id and await _try_asset_record_lock(db, normalized_upload_id):
                # A concurrent recovery may have already updated the session after commit.
                durable_meta = _load_meta(normalized_upload_id)
                durable_meta["upload_id"] = normalized_upload_id
                if durable_meta["status"] == "completing":
                    durable_meta["status"] = "completed"
                    _save_meta(normalized_upload_id, durable_meta)
                await _completed_image(db, user_id, durable_meta, f"edit:{image_id}")
            if boundary_cleanup_operation_id:
                await _recover_operation(db, boundary_cleanup_operation_id)
        except Exception:
            logger.exception("影像已提交，资产清理待恢复 image_id=%s", image_id)

    return result


def _operation_path(operation_id: str) -> Path:
    value = operation_id.strip()
    if not _OPERATION_ID_RE.fullmatch(value):
        raise WorkflowInputError("清理操作ID格式非法")
    return OPERATION_DIR / f"{value.lower()}.json"


def _save_operation(operation: dict) -> None:
    operation["updated_at"] = int(time.time())
    path = _operation_path(operation["operation_id"])
    path.parent.mkdir(parents=True, exist_ok=True)
    temp_path = path.with_name(f".{path.name}.{uuid4().hex}.tmp")
    try:
        temp_path.write_text(
            json.dumps(operation, ensure_ascii=False),
            encoding="utf-8",
        )
        temp_path.replace(path)
    finally:
        temp_path.unlink(missing_ok=True)


def _prepare_cleanup(
    kind: str,
    user_id: int,
    image_ids: list[int],
    image_paths: list[str],
    boundary_paths: list[str],
    layer_names: list[str],
    expected_boundary_paths: list[str],
    *,
    binary_result_ids: tuple[str, ...] = (),
    operation_id: str | None = None,
) -> str:
    operation_id = operation_id or uuid4().hex
    _save_operation({
        "operation_id": operation_id,
        "kind": kind,
        "status": "prepared",
        "user_id": user_id,
        "image_ids": image_ids,
        "image_paths": image_paths,
        "boundary_paths": boundary_paths,
        "layer_names": layer_names,
        "expected_boundary_paths": expected_boundary_paths,
        "binary_result_ids": binary_result_ids,
        "created_at": int(time.time()),
    })
    return operation_id


def _discard_cleanup(operation_id: str) -> None:
    _operation_path(operation_id).unlink(missing_ok=True)


def _load_operation(operation_id: str) -> dict:
    path = _operation_path(operation_id)
    if not path.exists():
        raise WorkflowNotFoundError("清理操作不存在")
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise RuntimeError("清理操作记录损坏") from exc


def _is_permanent_asset_path(path: Path) -> bool:
    resolved = path.resolve()
    return any(
        resolved.is_relative_to(root.resolve())
        for root in (IMAGE_DIR, SHAPEFILE_DIR)
    )


def _remove_permanent_asset(path_value: str) -> bool:
    path = Path(path_value)
    try:
        if not _is_permanent_asset_path(path):
            return False
        path.unlink(missing_ok=True)
        parent = path.parent
        if parent != IMAGE_DIR and parent != SHAPEFILE_DIR:
            try:
                parent.rmdir()
            except OSError:
                pass
        return True
    except OSError:
        return False


def _cleanup_failed_file_write(
    user_id: int, *, image_paths: Sequence[Path] = (), boundary_paths: Sequence[Path] = (),
) -> None:
    try:
        image_pending = [str(path) for path in image_paths if not _remove_permanent_asset(str(path))]
        boundary_pending = [str(path) for path in boundary_paths if not _remove_permanent_asset(str(path))]
        if image_pending or boundary_pending:
            _prepare_cleanup("compensation", user_id, [], image_pending, boundary_pending, [], [])
    except Exception:
        logger.exception("记录影像写入失败后待清理的文件失败 user_id=%s", user_id)


def _validate_permanent_asset_paths(paths: list[str]) -> None:
    if any(not _is_permanent_asset_path(Path(path)) for path in paths):
        raise WorkflowInputError("影像资产路径不在 uploads 目录内")


def _remove_binary_result_directory(result_id: str) -> bool:
    if not _OPERATION_ID_RE.fullmatch(result_id):
        return False
    directory = binary_storage_root() / result_id
    try:
        if directory.is_symlink():
            directory.unlink(missing_ok=True)
        else:
            shutil.rmtree(directory)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


async def finish_cleanup(operation_id: str) -> bool:
    try:
        operation = _load_operation(operation_id)
    except WorkflowNotFoundError:
        return True

    operation["status"] = "cleanup_pending"
    operation["image_paths"] = [
        path for path in operation["image_paths"]
        if not _remove_permanent_asset(path)
    ]
    operation["boundary_paths"] = [
        path for path in operation["boundary_paths"]
        if not _remove_permanent_asset(path)
    ]
    operation["binary_result_ids"] = [
        result_id for result_id in operation.get("binary_result_ids", [])
        if not await asyncio.to_thread(_remove_binary_result_directory, result_id)
    ]
    remaining_layers = []
    for layer_name in operation["layer_names"]:
        try:
            await delete_geotiff_layer(layer_name)
        except Exception:
            remaining_layers.append(layer_name)
    operation["layer_names"] = remaining_layers

    if any(operation[field] for field in ("image_paths", "boundary_paths", "layer_names", "binary_result_ids")):
        _save_operation(operation)
        return False
    _discard_cleanup(operation_id)
    return True


async def _compensate_new_assets(
    user_id: int,
    image_path: Path | None,
    boundary_paths: list[str],
    layer_name: str | None,
) -> None:
    if not image_path and not boundary_paths and not layer_name:
        return
    try:
        operation_id = _prepare_cleanup(
            "compensation",
            user_id,
            [],
            [str(image_path)] if image_path else [],
            boundary_paths,
            [layer_name] if layer_name else [],
            [],
        )
        await finish_cleanup(operation_id)
    except Exception:
        if image_path:
            _remove_path(image_path)
        for path in boundary_paths:
            _remove_path(path)
        if layer_name:
            try:
                await delete_geotiff_layer(layer_name)
            except Exception:
                pass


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
            await _compensate_new_assets(user_id, *compensation)
        except Exception:
            logger.exception("未提交的影像资产回收失败 user_id=%s", user_id)


async def delete_image(db, user_id: int, image_id: int) -> bool:
    image = await crud_images.get_image_by_id(db, image_id, user_id, lock=True)
    if not image:
        return False
    old_boundaries = _boundary_paths(image)
    _validate_permanent_asset_paths([
        path
        for path in [image.img_path, *old_boundaries.values()]
        if path
    ])
    layer_name = image.layer_name
    deleted = await crud_images.delete_image_with_files(db, image_id, user_id)
    operation_id = uuid4().hex
    if not await _try_asset_record_lock(db, operation_id):
        raise WorkflowConflictError("影像资产正在处理")
    operation_id = _prepare_cleanup(
        "image_delete",
        user_id,
        [image_id],
        [deleted["img_path"]] if deleted["img_path"] else [],
        deleted["boundary_paths"],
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
        await _recover_operation(db, operation_id)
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
    _validate_permanent_asset_paths([
        *deleted["img_paths"],
        *deleted["boundary_paths"],
    ])
    operation_id = _prepare_cleanup(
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


def prepare_binary_history_cleanup(user_id: int, result_ids: tuple[str, ...]) -> str:
    return _prepare_cleanup("binary_history_delete", user_id, [], [], [], [], [], binary_result_ids=result_ids)


async def finish_binary_history_cleanup(operation_id: str) -> None:
    try:
        await finish_cleanup(operation_id)
    except OSError:
        logger.exception("二值历史记录已删除，专属文件清理待恢复 operation_id=%s", operation_id)


def cancel_cleanup(operation_id: str) -> None:
    _discard_cleanup(operation_id)


async def _recover_operation(db, operation_id: str) -> None:
    if not await _try_asset_record_lock(db, operation_id):
        return
    operation = _load_operation(operation_id)
    status = operation["status"]
    if status not in {"prepared", "completing", "cleanup_pending"}:
        return
    kind = operation["kind"]
    if kind in {"image_delete", "replacement", "compensation"}:
        # Legacy rollback compensation may include a version whose commit actually succeeded.
        image_paths = operation["image_paths"]
        boundary_paths = [*operation["boundary_paths"], *operation.get("expected_boundary_paths", [])]
        paths, layers = await _cleanup_unreferenced_assets(
            db, [*image_paths, *boundary_paths], operation["layer_names"],
        )
        if not paths and not layers:
            _discard_cleanup(operation_id)
            return
        operation.update(status="cleanup_pending",
                         image_paths=[path for path in image_paths if path in paths],
                         boundary_paths=[path for path in boundary_paths if path in paths],
                         expected_boundary_paths=[], layer_names=layers)
        _save_operation(operation)
        return
    if kind == "user_image_delete":
        if status != "cleanup_pending" and await get_user_by_id(db, operation["user_id"], lock=True):
            _discard_cleanup(operation_id)
            return
    elif kind == "binary_history_delete":
        if status != "cleanup_pending" and (await db.scalars(select(BinaryChangeResult.id).where(
            BinaryChangeResult.id.in_(operation["binary_result_ids"]),
        ).order_by(BinaryChangeResult.id).with_for_update())).first():
            _discard_cleanup(operation_id)
            return
    else:
        return
    await finish_cleanup(operation_id)


async def recover_cleanup_operations(session_factory) -> None:
    for path in OPERATION_DIR.glob("*.json"):
        try:
            async with session_factory() as db:
                await _recover_operation(db, path.stem)
        except WorkflowNotFoundError:
            continue
        except Exception:
            logger.exception("影像清理记录待恢复 operation_id=%s", path.stem)

    for meta_file in upload_sessions.TMP_UPLOAD_DIR.glob(
        f"*/{upload_sessions.SESSION_META_FILE}"
    ):
        upload_id = meta_file.parent.name
        try:
            meta = _load_meta(upload_id)
            lock_file = meta_file.parent / upload_sessions.COMPLETE_LOCK_FILE
            if not upload_sessions.session_has_pending_assets(meta) and not lock_file.exists():
                continue
            async with session_factory() as db:
                if not await _try_asset_record_lock(db, upload_id):
                    continue
                meta = _load_meta(upload_id)
                meta["upload_id"] = upload_id
                if upload_sessions.session_has_pending_assets(meta):
                    if not (operation := meta.get("operation")):
                        continue
                    try:
                        await _completed_image(db, meta["user_id"], meta, operation)
                    except WorkflowConflictError:
                        pass
                if meta["status"] not in {"prepared", "completing"}:
                    lock_file.unlink(missing_ok=True)
        except (WorkflowConflictError, WorkflowNotFoundError):
            continue
        except Exception:
            logger.exception("影像上传会话待恢复 upload_id=%s", upload_id)


async def _periodic_asset_cleanup(session_factory) -> None:
    while True:
        await recover_cleanup_operations(session_factory)
        await asyncio.sleep(ASSET_CLEANUP_INTERVAL_SECONDS)


def start_cleanup_task(session_factory) -> None:
    global _asset_cleanup_task
    if _asset_cleanup_task is None or _asset_cleanup_task.done():
        _asset_cleanup_task = asyncio.create_task(_periodic_asset_cleanup(session_factory))


async def stop_cleanup_task() -> None:
    global _asset_cleanup_task
    task = _asset_cleanup_task
    _asset_cleanup_task = None
    if task:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass
