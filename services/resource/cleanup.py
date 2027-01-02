import asyncio
import json
import logging
import re
import time
from collections.abc import Collection, Sequence
from contextlib import nullcontext
from pathlib import Path
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from crud.image import map_publications, records as crud_images
from crud.resource.cleanup import list_identification_artifacts, try_asset_record_lock
from schemas.image.upload_id import UploadId, disk_upload_id
from services.binary_change.artifacts import binary_cleanup_directory
from services.change.storage import comparison_cleanup_directories
from services.identification.storage import classification_cleanup_directory, classification_directory_ids
from services.image import storage, upload_sessions
from services.image.errors import (
    WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError, WorkflowRecordCorruptError,
)
from services.resource import downloads, files
from utils.gis.classification_result_lock import classification_result_lock
from utils.gis.geoserver import delete_geotiff_layer


OPERATION_DIR = storage.UPLOAD_DIR / "operations"
_OPERATION_ID_RE = re.compile(r"^[0-9a-fA-F]{32}$")
logger = logging.getLogger(__name__)
_RESULT_FIELDS = ("identification_directory_ids", "comparison_result_ids", "binary_result_ids")


async def cleanup_unreferenced_assets(
    db: AsyncSession, paths: list[str], layers: list[str], identities: dict[str, files.FileIdentity],
) -> tuple[list[str], list[str]]:
    references = await _asset_references(db, paths, layers)
    return await _cleanup_assets(db, paths, layers, identities, references)


async def _asset_references(db: AsyncSession | None, paths: list[str], layers: list[str]) -> tuple[set[str], set[str]]:
    if db is None:
        return set(), set()
    return await crud_images.referenced_assets(db, set(paths), set(layers))


async def _cleanup_assets(
    db: AsyncSession | None,
    paths: list[str], layers: list[str], identities: dict[str, files.FileIdentity],
    references: tuple[set[str], set[str]], *, saved_sidecars: dict | None = None,
) -> tuple[list[str], list[str]]:
    referenced_paths, referenced_layers = references
    unreferenced_paths = set(paths) - referenced_paths
    pending_reads = await map_publications.sources_in_use(db, unreferenced_paths) if db is not None else set()
    pending_paths = await asyncio.to_thread(
        _pending_files, paths, referenced_paths | pending_reads, identities,
    )
    sidecars = await _find_map_sidecars(db, set(layers) - referenced_layers) if db is not None else {}
    if saved_sidecars:
        sidecars.update(saved_sidecars)
    return pending_paths + list(pending_reads), await _cleanup_layers(layers, referenced_layers, sidecars)


def _pending_files(
    paths: list[str], referenced: set[str], identities: dict[str, files.FileIdentity],
) -> list[str]:
    return [
        path for path in dict.fromkeys(paths)
        if path not in referenced and not _remove_permanent_asset(path, identities)
    ]


async def _cleanup_layers(
    layers: list[str], referenced_layers: set[str], sidecars: dict[str, dict],
) -> list[str]:
    pending_layers = []
    for layer in dict.fromkeys(layers):
        if layer in referenced_layers:
            continue
        try:
            await delete_geotiff_layer(layer)
        except Exception:
            pending_layers.append(layer)
            continue
        if assets := sidecars.get(layer):
            if await asyncio.to_thread(_pending_files, list(assets), set(), assets):
                pending_layers.append(layer)
    return pending_layers


async def _find_map_sidecars(db: AsyncSession, layers: Collection[str]) -> dict[str, dict]:
    batch_layers = {batch: layer for layer in layers if (batch := storage.map_layer_batch(layer)) is not None}
    sidecars = await map_publications.layer_sidecars(db, set(batch_layers))
    return {batch_layers[batch]: assets for batch, assets in sidecars.items()}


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


def _prepare_operation(
    kind: str, user_id: int, *, operation_id: str | None = None, retained_paths: Collection[str] = (), **targets,
) -> str:
    operation_id = operation_id or uuid4().hex
    operation = {
        "operation_id": operation_id,
        "kind": kind,
        "status": "prepared",
        "user_id": user_id,
        "created_at": int(time.time()),
        **targets,
    }
    _capture_assets(operation, retained_paths=retained_paths)
    save_operation(operation)
    return operation_id


def prepare_cleanup(
    kind: str,
    user_id: int,
    image_ids: list[int],
    image_paths: list[str],
    layer_names: list[str],
    *,
    operation_id: str | None = None,
    map_sidecars: dict | None = None,
) -> str:
    return _prepare_operation(
        kind, user_id, operation_id=operation_id, image_ids=image_ids, image_paths=image_paths,
        layer_names=layer_names,
        map_sidecars=map_sidecars,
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
    layer_names: list[str],
) -> str:
    """Protect the cleanup record until the caller's transaction ends."""
    operation_id = await _new_locked_operation_id(db, "系统正在处理这张影像的文件，请稍后再试")
    sidecars = await _find_map_sidecars(db, layer_names)
    return await asyncio.to_thread(
        prepare_cleanup,
        kind, user_id, image_ids, image_paths, layer_names, operation_id=operation_id, map_sidecars=sidecars,
    )


async def prepare_account_cleanup(
    db: AsyncSession, user_id: int, *,
    image_paths: list[str], layer_names: list[str],
    comparison_result_ids: tuple[int, ...], binary_result_ids: tuple[str, ...],
    upload_storage_ids: Sequence[UploadId],
) -> str:
    operation_id = await _new_locked_operation_id(db, "系统正在处理这个账号的相关文件，请稍后再注销")
    directories = await asyncio.to_thread(
        classification_directory_ids, await list_identification_artifacts(db, user_id),
    )
    retained_paths = set()
    if directories or comparison_result_ids or binary_result_ids:
        retained_paths = await crud_images.legacy_attachment_paths(db)
    return await asyncio.to_thread(
        _prepare_operation, "user_image_delete", user_id, operation_id=operation_id,
        retained_paths=retained_paths,
        image_paths=image_paths, layer_names=layer_names, map_sidecars=await _find_map_sidecars(db, layer_names),
        identification_directory_ids=sorted(directories), comparison_result_ids=comparison_result_ids,
        binary_result_ids=binary_result_ids, upload_storage_ids=upload_storage_ids,
    )


async def prepare_history_cleanup(
    db: AsyncSession, user_id: int, *, identification_artifacts: Sequence[tuple[str, str | None, str | None]] = (),
    comparison_result_ids: tuple[int, ...] = (), binary_result_ids: tuple[str, ...] = (),
) -> str:
    operation_id = await _new_locked_operation_id(db, "系统正在处理这些历史记录的文件，请稍后再删除")
    directories = await asyncio.to_thread(classification_directory_ids, identification_artifacts)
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
    root = storage.IMAGE_DIR.resolve()
    return resolved != root and resolved.is_relative_to(root)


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
        if identity is not None and parent.resolve() != storage.IMAGE_DIR.resolve():
            try:
                parent.rmdir()
            except OSError:
                pass
        return True
    except OSError:
        return False


def cleanup_failed_file_write(user_id: int, *, image_paths: Sequence[Path]) -> None:
    try:
        image_pending = [str(path) for path in image_paths if not _remove_permanent_asset(str(path))]
        if image_pending:
            prepare_cleanup("compensation", user_id, [], image_pending, [])
    except Exception:
        logger.exception("记录影像写入失败后待清理的文件失败 user_id=%s", user_id)


def validate_permanent_asset_paths(paths: list[str]) -> None:
    if any(not _is_permanent_asset_path(Path(path)) for path in paths):
        raise WorkflowInputError("影像文件的存放位置异常，系统无法处理该文件。请联系开发人员")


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


def _capture_assets(
    operation: dict, *, before_ns: int | None = None, retained_paths: Collection[str] = (),
) -> None:
    operation["file_identities"] = capture_image_assets(
        operation.get("image_paths", ()), before_ns=before_ns,
    )
    retained = {Path(path).resolve() for path in retained_paths}
    result_directories = {}
    for _, _, directory in _result_directories(operation):
        snapshot = files.snapshot_directory(directory, before_ns=before_ns)
        snapshot["files"] = {relative: identity for relative, identity in snapshot["files"].items()
                             if directory / relative not in retained}
        result_directories[str(directory)] = snapshot
    operation["result_directories"] = result_directories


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

    # Legacy cleanup records can contain boundary paths. They are not cleanup targets.
    paths = operation.get("image_paths", [])
    layer_names = operation.get("layer_names", [])
    references = await _asset_references(db, paths, layer_names)
    legacy = "file_identities" not in operation and "result_directories" not in operation
    if legacy:
        await asyncio.to_thread(_capture_assets, operation, before_ns=_legacy_record_time_ns(operation))
    if operation["status"] != "cleanup_pending" or legacy:
        # The checked database outcome is durable even if the next deletion is interrupted.
        operation["status"] = "cleanup_pending"
        await asyncio.to_thread(save_operation, operation)
    pending_paths, pending_layers = await _cleanup_assets(
        db, paths, layer_names, operation["file_identities"], references, saved_sidecars=operation.get("map_sidecars"),
    )

    directories = list(_result_directories(operation))
    referenced = set()
    if db is not None and any(field == "identification_directory_ids" for field, _, _ in directories):
        referenced = await asyncio.to_thread(
            classification_directory_ids, await list_identification_artifacts(db, operation["user_id"]),
        )
    remaining_results: dict[str, list] = {field: [] for field in _RESULT_FIELDS}
    for field, result_id, directory in directories:
        identification = field == "identification_directory_ids"
        if identification and result_id in referenced:
            continue
        snapshot = operation["result_directories"].get(str(directory))
        removed = snapshot is not None and not downloads.downloading_from(directory) and await asyncio.to_thread(
            _remove_result_directory, directory, snapshot, identification=identification,
        )
        if not removed and result_id not in remaining_results[field]:
            remaining_results[field].append(result_id)

    pending_uploads = []
    if db is not None and operation["kind"] == "user_image_delete":
        for value in operation.get("upload_storage_ids", ()):
            if (upload_id := disk_upload_id(value)) is not None and (
                not await try_asset_record_lock(db, upload_id)
                or not await asyncio.to_thread(upload_sessions.remove_account_session, upload_id, operation["user_id"])
            ):
                pending_uploads.append(upload_id)
    else:
        pending_uploads.extend(operation.get("upload_storage_ids", ()))

    if pending_paths or pending_layers or any(remaining_results.values()) or pending_uploads:
        operation.update(image_paths=pending_paths, layer_names=pending_layers,
                         upload_storage_ids=pending_uploads, **remaining_results)
        await asyncio.to_thread(save_operation, operation)
        return False
    cancel_cleanup(operation_id)
    return True


async def compensate_new_assets(
    user_id: int,
    image_path: Path | None,
    layer_name: str | None,
) -> None:
    if not image_path and not layer_name:
        return
    try:
        operation_id = prepare_cleanup(
            "compensation",
            user_id,
            [],
            [str(image_path)] if image_path else [],
            [layer_name] if layer_name else [],
        )
        await finish_cleanup(operation_id)
    except Exception:
        if image_path:
            _remove_permanent_asset(str(image_path))
        if layer_name:
            try:
                await delete_geotiff_layer(layer_name)
            except Exception:
                pass
