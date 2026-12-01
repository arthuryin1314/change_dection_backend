"""Durable version lifecycle, independently of the container implementation."""
import asyncio
from datetime import datetime, timezone
import hashlib
from pathlib import Path
import shutil
from uuid import uuid4

from sqlalchemy import select

from models.system_models import ModelBuildAttempt, SystemModelVersion
from schemas.model_manifest import ModelManifest, package_path
from services.model_registry import complete_model_validation
from model_worker.runtime import RuntimeFailure


LOG_LIMIT = 32 * 1024


class BuildWorker:
    def __init__(self, sessions, store, runtime, work_root: Path, gpu_pool=None):
        self.sessions, self.store, self.runtime = sessions, store, runtime
        self.work_root = work_root.resolve()
        self.work_root.mkdir(parents=True, exist_ok=True)
        self.gpu_pool = gpu_pool

    async def recover(self):
        """Called under the CLI's singleton DB lock after a crashed worker."""
        async with self.sessions() as db:
            attempts = (await db.scalars(select(ModelBuildAttempt).where(ModelBuildAttempt.finished_at.is_(None)))).all()
            for attempt in attempts:
                await asyncio.to_thread(self._cleanup, attempt.container_name)
                version = await db.get(SystemModelVersion, attempt.version_id)
                if version.status in ("BUILDING", "VALIDATING"):
                    version.status = "BUILD_FAILED" if version.status == "BUILDING" else "VALIDATION_FAILED"
                attempt.failure = {"code": "WORKER_INTERRUPTED", "message": "Worker 已中断；容器清理后可使用原资产重试"}
                attempt.stage = "FAILED"
                attempt.finished_at = datetime.now(timezone.utc)
            await db.commit()

    async def run_once(self) -> bool:
        async with self.sessions() as db:
            unfinished = await db.scalar(select(ModelBuildAttempt.id).where(ModelBuildAttempt.finished_at.is_(None)).limit(1))
            if unfinished is not None:
                raise RuntimeFailure("CLEANUP_PENDING", "先恢复未完成尝试的容器及目录，再继续消费队列")
            version = await db.scalar(select(SystemModelVersion).where(
                SystemModelVersion.status == "UPLOADING", SystemModelVersion.package_sha256.is_not(None),
            ).order_by(SystemModelVersion.id).with_for_update(skip_locked=True).limit(1))
            if version is None:
                return False
            version.status = "BUILDING"
            attempt = ModelBuildAttempt(version_id=version.id, stage="BUILDING", container_name="rs-build-" + uuid4().hex)
            db.add(attempt)
            await db.commit()
            version_id, attempt_id = version.id, attempt.id
            name = attempt.container_name
            pinned = await db.scalar(select(ModelBuildAttempt.image_digest).where(
                ModelBuildAttempt.version_id == version_id, ModelBuildAttempt.image_digest.is_not(None),
            ).order_by(ModelBuildAttempt.id).limit(1))
            workspace = self.work_root / name
            try:
                manifest = ModelManifest.model_validate(version.manifest)
                await self._blocking(self._materialize, version, workspace)
                digest, logs = await self._blocking(self.runtime.prepare, manifest, version.dependency_sha256, pinned)
                if pinned is not None and digest != pinned:
                    raise RuntimeFailure("IMAGE_CHANGED", "同一版本重试禁止更换运行环境镜像")
                attempt.image_digest = digest
                attempt.logs = logs[-LOG_LIMIT:]
                attempt.stage = version.status = "VALIDATING"
                await db.commit()
                if self.gpu_pool is None:
                    result, logs = await self._blocking(self.runtime.validate, manifest, digest, workspace, name)
                else:
                    while True:
                        candidates = await self._blocking(self.runtime.gpu_candidates, manifest, digest) if manifest.resources.gpu_count else []
                        async with self.gpu_pool.acquire(candidates, manifest.resources.gpu_count) as devices:
                            if devices is not None:
                                self.runtime.assigned_devices = devices
                                attempt.result = {"gpu_devices": devices}
                                await db.commit()
                                try:
                                    result, logs = await self._blocking(self.runtime.validate, manifest, digest, workspace, name)
                                    await self._blocking(self.runtime.cleanup, name)
                                finally:
                                    self.runtime.assigned_devices = None
                                break
                        await asyncio.sleep(2)
                attempt.logs = (attempt.logs + "\n" + logs)[-LOG_LIMIT:]
                # Successful publication is allowed only after cleanup succeeds.
                await asyncio.to_thread(self.runtime.cleanup, name)
                await asyncio.to_thread(self._remove_workspace, name)
                attempt.result = result
                attempt.stage = "AVAILABLE"
                attempt.finished_at = datetime.now(timezone.utc)
                await complete_model_validation(db, version_id, expected_package_sha256=version.package_sha256, image_digest=digest)
            except (Exception, asyncio.CancelledError) as error:
                cancelled = isinstance(error, asyncio.CancelledError)
                if cancelled:
                    error = RuntimeFailure("WORKER_INTERRUPTED", "Worker 已停止，验证未发布")
                await db.rollback()
                attempt = await db.get(ModelBuildAttempt, attempt_id)
                version = await db.get(SystemModelVersion, version_id)
                if version.status == "AVAILABLE":
                    # The publication transaction commits version, production
                    # pointer and successful attempt together. A lost COMMIT
                    # acknowledgement must not undo that durable result.
                    if cancelled:
                        raise asyncio.CancelledError
                    return True
                try:
                    await asyncio.to_thread(self._cleanup, name)
                except Exception as cleanup_error:
                    error = RuntimeFailure("CLEANUP_FAILED", str(cleanup_error), str(error))
                    cleaned = False
                else:
                    cleaned = True
                version.status = "BUILD_FAILED" if version.status == "BUILDING" else "VALIDATION_FAILED"
                code = error.code if isinstance(error, RuntimeFailure) else "WORKER_ERROR"
                logs = error.logs if isinstance(error, RuntimeFailure) else repr(error)
                attempt.failure = {"code": code, "message": str(error)[:2000]}
                attempt.logs = (attempt.logs + "\n" + logs)[-LOG_LIMIT:]
                attempt.stage = "FAILED"
                if cleaned:
                    attempt.finished_at = datetime.now(timezone.utc)
                await db.commit()
                if cancelled:
                    raise asyncio.CancelledError
        return True

    @staticmethod
    async def _blocking(function, *args, **kwargs):
        task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
        try:
            return await asyncio.shield(task)
        except asyncio.CancelledError:
            # A cancelled await cannot stop a Docker thread. Keep the DB/GPU
            # ownership until it returns and cleanup can be confirmed.
            try:
                await task
            except Exception:
                pass
            raise

    def _remove_workspace(self, name):
        workspace = self.work_root / name
        if workspace.exists():
            shutil.rmtree(workspace)

    def _cleanup(self, name):
        self.runtime.cleanup(name)
        self._remove_workspace(name)

    def _materialize(self, version, workspace):
        materialize_assets(self.store, version, workspace)


def materialize_assets(store, version, workspace):
    model = workspace / "model"
    model.mkdir(parents=True)
    for asset in version.asset_index:
        destination = model / package_path(asset["path"])
        destination.parent.mkdir(parents=True, exist_ok=True)
        with store.open_asset(version.storage_key, asset["sha256"]) as source, destination.open("xb") as target:
            digest = hashlib.sha256()
            size = 0
            while chunk := source.read(1024 * 1024):
                target.write(chunk)
                digest.update(chunk)
                size += len(chunk)
        if digest.hexdigest() != asset["sha256"] or size != asset["size"]:
            raise RuntimeFailure("ASSET_CHANGED", "模型资产已改变，需要重新上传新版本")
