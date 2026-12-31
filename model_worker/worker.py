"""Execute model builds and validation with the configured runtime."""
import asyncio
from pathlib import Path
import shutil

from model_worker.runtime import RuntimeFailure, materialize_assets, run_blocking
from schemas.model.manifest import ModelManifest
from services.model import builds


class BuildWorker:
    def __init__(self, sessions, store, runtime, work_root: Path, gpu_pool=None):
        self.sessions, self.store, self.runtime = sessions, store, runtime
        self.work_root = work_root.resolve()
        self.work_root.mkdir(parents=True, exist_ok=True)
        self.gpu_pool = gpu_pool

    async def recover(self):
        """Called under the CLI's singleton DB lock after a crashed worker."""
        async with self.sessions() as db:
            await builds.recover_builds(db, self._cleanup)

    async def run_once(self) -> bool:
        async with self.sessions() as db:
            try:
                claimed = await builds.claim_build(db)
            except builds.BuildCleanupPending as error:
                raise RuntimeFailure("CLEANUP_PENDING", str(error)) from error
            if claimed is None:
                return False
            version, attempt, pinned, accepted_at = claimed
            attempt_id = attempt.id
            name = attempt.container_name
            workspace = self.work_root / name
            loop = asyncio.get_running_loop()

            def output_check_started():
                asyncio.run_coroutine_threadsafe(builds.begin_output_check(db, attempt), loop).result()

            async def test_run(devices=None):
                await builds.begin_test_run(db, attempt, devices)
                return await run_blocking(
                    self.runtime.validate, manifest, digest, workspace, name, on_output_check_started=output_check_started,
                )

            try:
                manifest = ModelManifest.model_validate(version.manifest)
                await run_blocking(materialize_assets, self.store, version, workspace)
                digest, logs = await run_blocking(self.runtime.prepare, manifest, version.dependency_sha256, pinned)
                if pinned is not None and digest != pinned:
                    raise RuntimeFailure("IMAGE_CHANGED", "同一版本重新验证时，平台使用的运行镜像与上次不一致，验证已停止。请联系开发人员。")
                await builds.begin_validation(db, version, attempt, digest, logs)
                if self.gpu_pool is None:
                    result, logs = await test_run()
                else:
                    self.runtime.check_resource_policy(manifest)
                    gpu_count = manifest.resources.gpu_count
                    while True:
                        candidates = await run_blocking(self.runtime.gpu_candidates, manifest, digest) if gpu_count else []
                        async with self.gpu_pool.acquire(candidates, gpu_count, request=("validation", accepted_at)) as devices:
                            if devices is not None:
                                self.runtime.assigned_devices = devices
                                try:
                                    result, logs = await test_run(devices)
                                    await run_blocking(self.runtime.cleanup, name)
                                finally:
                                    self.runtime.assigned_devices = None
                                break
                        await builds.record_gpu_wait(db, attempt, "GPU_REQUIREMENTS" if len(candidates) < gpu_count else "GPU_BUSY")
                        await asyncio.sleep(2)
                # Successful publication is allowed only after cleanup succeeds.
                await asyncio.to_thread(self.runtime.cleanup, name)
                await asyncio.to_thread(self._remove_workspace, name)
                await builds.publish_build(db, version, attempt, digest=digest, result=result, logs=logs)
            except (Exception, asyncio.CancelledError) as error:
                cancelled = isinstance(error, asyncio.CancelledError)
                if cancelled:
                    error = RuntimeFailure("WORKER_INTERRUPTED", "验证服务已停止，本次验证结果未发布。请联系开发人员，恢复后可用原包重新验证。")
                unpublished = await builds.reload_unpublished_build(db, attempt_id)
                if unpublished is None:
                    if cancelled:
                        raise asyncio.CancelledError
                    return True
                version, attempt = unpublished
                try:
                    await asyncio.to_thread(self._cleanup, name)
                except Exception as cleanup_error:
                    error = RuntimeFailure("CLEANUP_FAILED", str(cleanup_error), str(error))
                    cleaned = False
                else:
                    cleaned = True
                code = error.code if isinstance(error, RuntimeFailure) else "WORKER_ERROR"
                logs = error.logs if isinstance(error, RuntimeFailure) else repr(error)
                await builds.fail_build(db, version, attempt, code=code, message=str(error), logs=logs, cleaned=cleaned)
                if cancelled:
                    raise asyncio.CancelledError
        return True

    def _remove_workspace(self, name):
        workspace = self.work_root / name
        if workspace.exists():
            shutil.rmtree(workspace)

    def _cleanup(self, name):
        self.runtime.cleanup(name)
        self._remove_workspace(name)
