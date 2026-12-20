import asyncio
import json
import logging
import re
import shutil
import time
from collections.abc import Sequence
from pathlib import Path
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from crud.image import records as crud_images
from crud.resource.cleanup import try_asset_record_lock
from services.binary_change.artifacts import binary_storage_root
from services.image import storage
from services.image.errors import WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError
from utils.gis.geoserver import delete_geotiff_layer


OPERATION_DIR = storage.UPLOAD_DIR / "operations"
_OPERATION_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
logger = logging.getLogger(__name__)


def _remove_path(path: str | Path | None) -> bool:
    if not path:
        return True
    return _remove_permanent_asset(str(path))


async def cleanup_unreferenced_assets(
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


def _operation_path(operation_id: str) -> Path:
    value = operation_id.strip()
    if not _OPERATION_ID_RE.fullmatch(value):
        raise WorkflowInputError("清理操作ID格式非法")
    return OPERATION_DIR / f"{value.lower()}.json"


def save_operation(operation: dict) -> None:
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


def prepare_cleanup(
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
    save_operation({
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


async def prepare_locked_cleanup(
    db: AsyncSession,
    kind: str,
    user_id: int,
    image_ids: list[int],
    image_paths: list[str],
    boundary_paths: list[str],
    layer_names: list[str],
    expected_boundary_paths: list[str],
) -> str:
    """Protect the cleanup record until the caller's transaction ends."""
    operation_id = uuid4().hex
    if not await try_asset_record_lock(db, operation_id):
        raise WorkflowConflictError("影像资产正在处理")
    return prepare_cleanup(
        kind, user_id, image_ids, image_paths, boundary_paths, layer_names,
        expected_boundary_paths, operation_id=operation_id,
    )


def cancel_cleanup(operation_id: str) -> None:
    _operation_path(operation_id).unlink(missing_ok=True)


def load_operation(operation_id: str) -> dict:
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
        for root in (storage.IMAGE_DIR, storage.SHAPEFILE_DIR)
    )


def _remove_permanent_asset(path_value: str) -> bool:
    path = Path(path_value)
    try:
        if not _is_permanent_asset_path(path):
            return False
        path.unlink(missing_ok=True)
        parent = path.parent
        if parent not in (storage.IMAGE_DIR, storage.SHAPEFILE_DIR):
            try:
                parent.rmdir()
            except OSError:
                pass
        return True
    except OSError:
        return False


def cleanup_failed_file_write(
    user_id: int, *, image_paths: Sequence[Path] = (), boundary_paths: Sequence[Path] = (),
) -> None:
    try:
        image_pending = [str(path) for path in image_paths if not _remove_permanent_asset(str(path))]
        boundary_pending = [str(path) for path in boundary_paths if not _remove_permanent_asset(str(path))]
        if image_pending or boundary_pending:
            prepare_cleanup("compensation", user_id, [], image_pending, boundary_pending, [], [])
    except Exception:
        logger.exception("记录影像写入失败后待清理的文件失败 user_id=%s", user_id)


def validate_permanent_asset_paths(paths: list[str]) -> None:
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
        operation = load_operation(operation_id)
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
        save_operation(operation)
        return False
    cancel_cleanup(operation_id)
    return True


async def compensate_new_assets(
    user_id: int,
    image_path: Path | None,
    boundary_paths: list[str],
    layer_name: str | None,
) -> None:
    if not image_path and not boundary_paths and not layer_name:
        return
    try:
        operation_id = prepare_cleanup(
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


def prepare_binary_history_cleanup(user_id: int, result_ids: tuple[str, ...]) -> str:
    return prepare_cleanup("binary_history_delete", user_id, [], [], [], [], [], binary_result_ids=result_ids)


async def finish_binary_history_cleanup(operation_id: str) -> None:
    try:
        await finish_cleanup(operation_id)
    except OSError:
        logger.exception("二值历史记录已删除，专属文件清理待恢复 operation_id=%s", operation_id)
