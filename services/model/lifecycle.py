"""Validation results and administrator-controlled model version lifecycle."""
import asyncio
from datetime import datetime, timezone
import re

from sqlalchemy.ext.asyncio import AsyncSession

from crud.model import builds, catalog
from models.system_models import SystemModel, SystemModelVersion
from services.model.registry import MODEL_NOT_FOUND_MESSAGE, VERSION_NOT_FOUND_MESSAGE, ModelConflict, ModelNotFound
from services.model.storage import InvalidModelAssets, ModelAssetStore, check_model_version_assets
from services.model.validation_notifications import lock_validation_initiator, register_validation


async def complete_model_validation(
    db: AsyncSession, version_id: int, *, expected_package_sha256: str, image_digest: str,
) -> SystemModelVersion:
    """Record validation for the immutable package currently being tested."""
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_digest):
        raise ValueError("需要有效的运行环境镜像摘要")
    records = await catalog.lock_version_for_publication(db, version_id)
    if records is None:
        raise ValueError("模型版本不存在")
    _, version = records
    if (version.status != "VALIDATING" or version.package_sha256 is None
            or version.package_sha256 != expected_package_sha256 or version.storage_key is None):
        raise ValueError("只有对应不可变模型包的验证中版本可以接受验证成功结果")
    version.image_digest = image_digest
    version.status = "AVAILABLE"
    commit = asyncio.create_task(db.commit())
    try:
        await asyncio.shield(commit)
    except asyncio.CancelledError:
        # Finish an already-sent COMMIT before Worker decides whether to record
        # failure; the durable row may already be AVAILABLE.
        await commit
        raise
    return version


async def retry_model_validation(db: AsyncSession, model_id: int, version_id: int, initiator_id: int) -> str:
    await lock_validation_initiator(db, initiator_id)
    model = await catalog.lock_system_model(db, model_id)
    version = await catalog.get_model_version(db, model_id, version_id, lock=True) if model is not None else None
    if model is None or version is None:
        raise ModelNotFound(VERSION_NOT_FOUND_MESSAGE)
    if version.status not in ("BUILD_FAILED", "VALIDATION_FAILED") or version.package_sha256 is None:
        raise ModelConflict("只有运行环境准备失败或验证失败的版本才能重新验证。请先点“刷新状态”核对。")
    if await builds.has_unfinished_attempt(db, version_id):
        raise ModelConflict("上次验证的临时文件或运行环境尚未清理，无法重新验证。请联系开发人员。")
    version.status = "UPLOADING"
    await register_validation(db, model, version, initiator_id)
    await db.commit()
    return version.status


async def _lock_model_version(
    db: AsyncSession, model_id: int, version_id: int,
) -> tuple[SystemModel, SystemModelVersion]:
    # Submission uses the same model-first order, so it resolves an entire version switch.
    model = await catalog.lock_system_model(db, model_id)
    if model is None:
        raise ModelNotFound(MODEL_NOT_FOUND_MESSAGE)
    version = await catalog.get_model_version(db, model_id, version_id, lock=True)
    if version is None:
        raise ModelNotFound(VERSION_NOT_FOUND_MESSAGE)
    return model, version


async def publish_production_version(
    db: AsyncSession, model_id: int, version_id: int, store: ModelAssetStore, *, restore: bool = False,
) -> int:
    if await catalog.get_system_model(db, model_id) is None:
        raise ModelNotFound(MODEL_NOT_FOUND_MESSAGE)
    version = await catalog.get_model_version(db, model_id, version_id)
    if version is None:
        raise ModelNotFound(VERSION_NOT_FOUND_MESSAGE)
    required_status = "OFFLINE" if restore else "AVAILABLE"
    if version.status != required_status or not re.fullmatch(r"sha256:[a-f0-9]{64}", version.image_digest or ""):
        raise ModelConflict("该版本当前无法执行此操作。请刷新后核对验证状态和使用状态。")

    # The database prevents changes to the package and validated digest. Release
    # the read transaction during file I/O, then verify the same identity and
    # status under the lock shared with other catalog writers and submissions.
    db.expunge(version)
    await db.rollback()
    try:
        verified = await asyncio.to_thread(check_model_version_assets, version, store, force_recheck=True)
    except InvalidModelAssets as exc:
        raise ModelConflict(str(exc)) from exc

    model, locked_version = await _lock_model_version(db, model_id, version_id)
    if ((locked_version.status, locked_version.image_digest, locked_version.package_sha256, locked_version.storage_key)
            != (version.status, version.image_digest, version.package_sha256, version.storage_key)):
        raise ModelConflict("该版本的状态已变化。请刷新版本列表后再操作。")
    if not await asyncio.to_thread(verified.matches, locked_version, store):
        raise ModelConflict("该版本的模型文件发生变化。请核对文件后再操作。")
    locked_version.status = "AVAILABLE"
    model.production_version_id = version_id
    await db.commit()
    return version_id


async def retire_model_version(db: AsyncSession, model_id: int, version_id: int, admin_id: int) -> int | None:
    model, version = await _lock_model_version(db, model_id, version_id)
    if version.status not in ("AVAILABLE", "OFFLINE"):
        raise ModelConflict("只有通过验证的版本可以停用。请先核对版本状态。")
    if model.production_version_id == version.id:
        model.production_version_id = None
    if version.status == "AVAILABLE":
        version.status = "OFFLINE"
        version.offlined_by = admin_id
        version.offlined_at = datetime.now(timezone.utc)
    await db.commit()
    return model.production_version_id
