"""Build-attempt coordination and transaction boundaries."""
import asyncio
from collections.abc import Callable
from datetime import datetime, timezone
from typing import cast
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from crud.model import builds
from models.system_models import ModelBuildAttempt, SystemModelVersion
from services.model.lifecycle import complete_model_validation


LOG_LIMIT = 32 * 1024


class BuildCleanupPending(Exception):
    pass


async def recover_builds(db: AsyncSession, cleanup: Callable[[str], None]) -> None:
    for attempt in await builds.list_unfinished_attempts(db):
        await asyncio.to_thread(cleanup, attempt.container_name)
        version = await builds.get_attempt_version(db, attempt)
        if version.status in ("BUILDING", "VALIDATING"):
            version.status = "BUILD_FAILED" if version.status == "BUILDING" else "VALIDATION_FAILED"
        attempt.failure = {"code": "WORKER_INTERRUPTED", "message": "上次构建已中断。临时环境清理完成后，可点“重新验证”使用原模型包，无需重新上传。"}
        attempt.stage = "FAILED"
        attempt.finished_at = datetime.now(timezone.utc)
    await db.commit()


async def claim_build(db: AsyncSession) -> tuple[SystemModelVersion, ModelBuildAttempt, str | None] | None:
    if await builds.has_unfinished_attempt(db):
        raise BuildCleanupPending("先恢复未完成尝试的容器及目录，再继续消费队列")
    version = await builds.lock_next_queued_version(db)
    if version is None:
        return None
    version.status = "BUILDING"
    attempt = ModelBuildAttempt(version_id=version.id, stage="BUILDING", container_name="rs-build-" + uuid4().hex)
    builds.add_build_attempt(db, attempt)
    await db.commit()
    return version, attempt, await builds.get_pinned_image_digest(db, version.id)


async def begin_validation(
    db: AsyncSession, version: SystemModelVersion, attempt: ModelBuildAttempt, digest: str, logs: str,
) -> None:
    attempt.image_digest = digest
    attempt.logs = logs[-LOG_LIMIT:]
    attempt.stage = version.status = "VALIDATING"
    await db.commit()


async def record_validation_devices(db: AsyncSession, attempt: ModelBuildAttempt, devices: list[str]) -> None:
    attempt.result = {"gpu_devices": devices}
    await db.commit()


async def publish_build(
    db: AsyncSession, version: SystemModelVersion, attempt: ModelBuildAttempt, *,
    digest: str, result: dict, logs: str,
) -> None:
    attempt.logs = (attempt.logs + "\n" + logs)[-LOG_LIMIT:]
    attempt.result = result
    attempt.stage = "AVAILABLE"
    attempt.finished_at = datetime.now(timezone.utc)
    # Claiming only selects versions with an immutable package identity.
    await complete_model_validation(
        db, version.id, expected_package_sha256=cast(str, version.package_sha256), image_digest=digest,
    )


async def reload_unpublished_build(
    db: AsyncSession, attempt_id: int,
) -> tuple[SystemModelVersion, ModelBuildAttempt] | None:
    await db.rollback()
    attempt = await builds.get_build_attempt(db, attempt_id)
    version = await builds.get_attempt_version(db, attempt)
    # A lost COMMIT acknowledgement must not undo a durable validation, even
    # if an administrator has since stopped that version.
    if version.status in ("AVAILABLE", "OFFLINE"):
        return None
    return version, attempt


async def fail_build(
    db: AsyncSession, version: SystemModelVersion, attempt: ModelBuildAttempt, *,
    code: str, message: str, logs: str, cleaned: bool,
) -> None:
    version.status = "BUILD_FAILED" if version.status == "BUILDING" else "VALIDATION_FAILED"
    attempt.failure = {"code": code, "message": message[:2000]}
    attempt.logs = (attempt.logs + "\n" + logs)[-LOG_LIMIT:]
    attempt.stage = "FAILED"
    if cleaned:
        attempt.finished_at = datetime.now(timezone.utc)
    await db.commit()
