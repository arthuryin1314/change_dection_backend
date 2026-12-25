import asyncio
import json
import logging
import re
import time
from collections.abc import Sequence
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from crud.image import records as crud_images
from crud.resource.cleanup import list_identification_artifacts, try_asset_record_lock
from services.binary_change.artifacts import binary_cleanup_directory
from services.change.storage import comparison_cleanup_directories
from services.identification.storage import classification_cleanup_directory, classification_result_root
from services.image import storage
from services.image.errors import (
    WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError, WorkflowRecordCorruptError,
)
from services.resource import files
from utils.gis.classification_result_lock import classification_result_lock
from utils.gis.geoserver import delete_geotiff_layer


OPERATION_DIR = storage.UPLOAD_DIR / "operations"
_OPERATION_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
logger = logging.getLogger(__name__)
_FILE_FIELDS = ("image_paths", "boundary_paths", "expected_boundary_paths")
_RESULT_FIELDS = ("identification_directory_ids", "comparison_result_ids", "binary_result_ids")


def _remove_path(path: str | Path | None) -> bool:
    if not path:
        return True
    return _remove_permanent_asset(str(path))


async def cleanup_unreferenced_assets(
    db: AsyncSession, paths: list[str], layers: list[str], identities: dict[str, files.FileIdentity],
) -> tuple[list[str], list[str]]:
    references = await _asset_references(db, paths, layers)
    return await _cleanup_assets(paths, layers, identities, references)


async def _asset_references(db: AsyncSession | None, paths: list[str], layers: list[str]) -> tuple[set[str], set[str]]:
    if db is None:
        return set(), set()
    return await crud_images.referenced_assets(db, set(paths), set(layers))


async def _cleanup_assets(
    paths: list[str], layers: list[str], identities: dict[str, files.FileIdentity],
    references: tuple[set[str], set[str]],
) -> tuple[list[str], list[str]]:
    referenced_paths, referenced_layers = references
    pending_paths = await asyncio.to_thread(_pending_files, paths, referenced_paths, identities)
    return pending_paths, await _cleanup_layers(layers, referenced_layers)


def _pending_files(
    paths: list[str], referenced: set[str], identities: dict[str, files.FileIdentity],
) -> list[str]:
    return [
        path for path in dict.fromkeys(paths)
        if path not in referenced and not _remove_permanent_asset(path, identities)
    ]


async def _cleanup_layers(layers: list[str], referenced_layers: set[str]) -> list[str]:
    pending_layers = []
    for layer in dict.fromkeys(layers):
        if layer in referenced_layers:
            continue
        try:
            await delete_geotiff_layer(layer)
        except Exception:
            pending_layers.append(layer)
    return pending_layers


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


def _prepare_operation(kind: str, user_id: int, *, operation_id: str | None = None, **targets) -> str:
    operation_id = operation_id or uuid4().hex
    operation = {
        "operation_id": operation_id,
        "kind": kind,
        "status": "prepared",
        "user_id": user_id,
        "created_at": int(time.time()),
        **targets,
    }
    _capture_assets(operation)
    save_operation(operation)
    return operation_id


def prepare_cleanup(
    kind: str,
    user_id: int,
    image_ids: list[int],
    image_paths: list[str],
    boundary_paths: list[str],
    layer_names: list[str],
    expected_boundary_paths: list[str],
    *,
    operation_id: str | None = None,
) -> str:
    return _prepare_operation(
        kind, user_id, operation_id=operation_id, image_ids=image_ids, image_paths=image_paths,
        boundary_paths=boundary_paths, layer_names=layer_names, expected_boundary_paths=expected_boundary_paths,
    )


async def _new_locked_operation_id(db: AsyncSession, message: str) -> str:
    operation_id = uuid4().hex
    if not await try_asset_record_lock(db, operation_id):
        raise WorkflowConflictError(message)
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
    operation_id = await _new_locked_operation_id(db, "系统正在处理这张影像的文件，请稍后再试")
    return await asyncio.to_thread(
        prepare_cleanup,
        kind, user_id, image_ids, image_paths, boundary_paths, layer_names,
        expected_boundary_paths, operation_id=operation_id,
    )


async def prepare_account_cleanup(
    db: AsyncSession, user_id: int, *,
    image_paths: list[str], boundary_paths: list[str], layer_names: list[str],
    comparison_result_ids: tuple[int, ...], binary_result_ids: tuple[str, ...],
) -> str:
    operation_id = await _new_locked_operation_id(db, "系统正在处理这个账号的相关文件，请稍后再注销")
    directories = await asyncio.to_thread(
        _identification_directory_ids, await list_identification_artifacts(db, user_id),
    )
    return await asyncio.to_thread(
        _prepare_operation, "user_image_delete", user_id, operation_id=operation_id,
        image_paths=image_paths, boundary_paths=boundary_paths, layer_names=layer_names,
        identification_directory_ids=sorted(directories), comparison_result_ids=comparison_result_ids,
        binary_result_ids=binary_result_ids,
    )


async def prepare_history_cleanup(
    db: AsyncSession, user_id: int, *, identification_artifacts: Sequence[tuple[str, str | None, str | None]] = (),
    comparison_result_ids: tuple[int, ...] = (), binary_result_ids: tuple[str, ...] = (),
) -> str:
    operation_id = await _new_locked_operation_id(db, "系统正在处理这些历史记录的文件，请稍后再删除")
    directories = await asyncio.to_thread(_identification_directory_ids, identification_artifacts)
    return await asyncio.to_thread(
        _prepare_operation, "history_delete", user_id, operation_id=operation_id,
        identification_result_ids=[result_id for result_id, _, _ in identification_artifacts],
        identification_directory_ids=sorted(directories),
        comparison_result_ids=comparison_result_ids, binary_result_ids=binary_result_ids,
    )


def cancel_cleanup(operation_id: str) -> None:
    _operation_path(operation_id).unlink(missing_ok=True)


def load_operation(operation_id: str) -> dict:
    path = _operation_path(operation_id)
    try:
        operation = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise WorkflowNotFoundError("清理操作不存在") from exc
    except OSError as exc:
        raise RuntimeError("无法读取清理操作记录") from exc
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise WorkflowRecordCorruptError("清理操作记录损坏") from exc
    if not isinstance(operation, dict):
        raise WorkflowRecordCorruptError("清理操作记录损坏")
    return operation


def _is_permanent_asset_path(path: Path) -> bool:
    resolved = path.resolve()
    return any(
        resolved != root and resolved.is_relative_to(root)
        for root in (storage.IMAGE_DIR.resolve(), storage.SHAPEFILE_DIR.resolve())
    )


def _remove_permanent_asset(
    path_value: str, identities: dict[str, files.FileIdentity] | None = None,
) -> bool:
    path = Path(path_value)
    try:
        if not _is_permanent_asset_path(path):
            return False
        identity = files.snapshot_file(path) if identities is None else identities.get(path_value)
        if not files.remove_file(path, identity):
            return False
        parent = path.parent
        if identity is not None and parent.resolve() not in (storage.IMAGE_DIR.resolve(), storage.SHAPEFILE_DIR.resolve()):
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
        raise WorkflowInputError("影像文件的存放位置异常，系统无法处理该文件。请联系开发人员")


def _identification_directory_ids(artifacts: Sequence[tuple[str, str | None, str | None]]) -> set[str]:
    if not artifacts:
        return set()
    root = classification_result_root().resolve()
    directory_ids = set()
    for result_id, classes_path, mask_path in artifacts:
        directory_ids.add(result_id)
        for path in (classes_path, mask_path):
            if path is not None:
                parent = Path(path).parent.resolve()
                if parent.parent == root and parent.name.casefold() != ".locks":
                    directory_ids.add(parent.name)
    return directory_ids


def _result_directories(operation: dict):
    for result_id in operation.get("identification_directory_ids", operation.get("identification_result_ids", ())):
        yield "identification_directory_ids", result_id, classification_cleanup_directory(result_id)
    for result_id in operation.get("comparison_result_ids", ()):
        for directory in comparison_cleanup_directories(result_id):
            yield "comparison_result_ids", result_id, directory
    for result_id in operation.get("binary_result_ids", ()):
        yield "binary_result_ids", result_id, binary_cleanup_directory(result_id)


def capture_image_assets(
    paths: Sequence[str], *, before_ns: int | None = None, newer_is_unverified: bool = False,
) -> dict[str, files.FileIdentity]:
    return {
        value: files.snapshot_file(Path(value), before_ns=before_ns, newer_is_unverified=newer_is_unverified)
        for value in dict.fromkeys(paths) if _is_permanent_asset_path(Path(value))
    }


def _capture_assets(operation: dict, *, before_ns: int | None = None) -> None:
    operation["file_identities"] = capture_image_assets(
        [path for field in _FILE_FIELDS for path in operation.get(field, ())], before_ns=before_ns,
    )
    operation["result_directories"] = {
        str(directory): files.snapshot_directory(directory, before_ns=before_ns)
        for _, _, directory in _result_directories(operation)
    }


def _legacy_record_time_ns(operation: dict) -> int:
    recorded_at = operation.get("created_at")
    if recorded_at is None and operation["status"] in {"prepared", "completing"}:
        recorded_at = operation.get("updated_at")
    return recorded_at * 1_000_000_000 if type(recorded_at) is int and recorded_at > 0 else 0


def _remove_result_directory(directory: Path, snapshot: files.DirectorySnapshot, *, identification: bool) -> bool:
    if not any(snapshot.values()):
        return True
    try:
        with classification_result_lock(directory, timeout_seconds=2) if identification else nullcontext():
            return files.remove_directory(directory, snapshot)
    except (OSError, RuntimeError, ValueError):
        return False


async def finish_cleanup(operation_id: str, *, db: AsyncSession | None = None) -> bool:
    try:
        operation = load_operation(operation_id)
    except WorkflowNotFoundError:
        return True

    paths = [path for field in _FILE_FIELDS for path in operation.get(field, ())]
    layer_names = operation.get("layer_names", [])
    references = await _asset_references(db, paths, layer_names)
    legacy = "file_identities" not in operation and "result_directories" not in operation
    if legacy:
        await asyncio.to_thread(_capture_assets, operation, before_ns=_legacy_record_time_ns(operation))
    if operation["status"] != "cleanup_pending" or legacy:
        # The checked database outcome is durable even if the next deletion is interrupted.
        operation["status"] = "cleanup_pending"
        await asyncio.to_thread(save_operation, operation)
    pending_paths, pending_layers = await _cleanup_assets(paths, layer_names, operation["file_identities"], references)

    directories = list(_result_directories(operation))
    referenced = set()
    if db is not None and any(field == "identification_directory_ids" for field, _, _ in directories):
        referenced = await asyncio.to_thread(
            _identification_directory_ids, await list_identification_artifacts(db, operation["user_id"]),
        )
    remaining_results: dict[str, list] = {field: [] for field in _RESULT_FIELDS}
    for field, result_id, directory in directories:
        identification = field == "identification_directory_ids"
        if identification and result_id in referenced:
            continue
        snapshot = operation["result_directories"].get(str(directory))
        removed = snapshot is not None and await asyncio.to_thread(
            _remove_result_directory, directory, snapshot, identification=identification,
        )
        if not removed and result_id not in remaining_results[field]:
            remaining_results[field].append(result_id)

    if pending_paths or pending_layers or any(remaining_results.values()):
        for field in _FILE_FIELDS:
            operation[field] = [path for path in operation.get(field, ()) if path in pending_paths]
        operation.update(layer_names=pending_layers, **remaining_results)
        await asyncio.to_thread(save_operation, operation)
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
