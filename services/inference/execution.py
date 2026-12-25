"""Coordinate job ownership, recovery, and outcome transactions for the worker."""
import asyncio
import json
import logging
from uuid import uuid4

from crud.binary_change import tasks as binary_tasks
from crud.identification import results as classification_results
from crud.inference import jobs
from crud.model.catalog import get_version
from model_worker.runtime import RuntimeFailure
from rs_runner import PAIRED_INPUT_FAILURES
from rs_runner.alignment import ALIGNMENT_VALIDATION_FAILED, AlignmentValidationError
from schemas.model.manifest import ModelManifest
from services.binary_change.artifacts import BinaryArtifactError
from services.inference.errors import FAILURE_MESSAGES, inference_failure_message


logger = logging.getLogger(__name__)


class InferenceExecution:
    def __init__(self, sessions, worker, gpu_pool, ownership):
        self.sessions, self.worker = sessions, worker
        self.gpu_pool, self.ownership = gpu_pool, ownership
        self.worker_id = uuid4().hex

    async def recover(self):
        async with self.sessions() as db:
            ids = await jobs.list_recoverable_job_ids(db)
        for job_id in ids:
            async with self.ownership.acquire(["job:" + job_id], 1, check_occupancy=False) as owned:
                if owned is None:
                    continue
                async with self.sessions() as db:
                    job = await jobs.lock_job(db, job_id)
                    if job is None or job.finished_at is not None or job.status == "QUEUED":
                        continue
                    if job.binary_result_id is not None:
                        await self._recover_binary(db, job)
                        continue
                    await self.worker.cleanup(job.container_name)
                    row = await classification_results.get_inference_result(db, job.result_id)
                    if row.status == "SUCCEEDED":
                        job.record_success()
                        await db.commit()
                        continue
                    await self.worker.remove_result(job.result_id)
                    if job.has_failed:
                        job.finish_cleanup()
                        await db.commit()
                    else:
                        await self._fail(db, job, RuntimeFailure("WORKER_INTERRUPTED", "推理 Worker 已中断，容器清理后可重新提交"))

    async def _recover_binary(self, db, job):
        interrupted = RuntimeFailure("WORKER_INTERRUPTED", FAILURE_MESSAGES["WORKER_INTERRUPTED"])
        try:
            await self.worker.cleanup(job.container_name)
            if job.status != "SUCCEEDED":
                await self.worker.remove_result(job.binary_result_id, binary=True)
        except Exception:
            if job.status == "RUNNING":
                await self._fail(db, job, interrupted, cleaned=False)
            raise
        if job.status == "SUCCEEDED" or job.has_failed:
            job.finish_cleanup()
            await db.commit()
        else:
            await self._fail(db, job, interrupted)

    async def run_once(self):
        await self.recover()
        async with self.sessions() as db:
            job = await jobs.lock_next_queued_job(db)
            if job is None:
                return False
            async with self.ownership.acquire(["job:" + job.id], 1, check_occupancy=False) as owned:
                if owned is None:
                    return False
                try:
                    version = await get_version(db, job.version_id)
                    manifest = ModelManifest.model_validate(version.manifest)
                    digest, candidates = await self.worker.prepare(version, manifest)
                except Exception as error:
                    await self._fail(db, job, error)
                    return True
                async with self.gpu_pool.acquire(candidates, manifest.resources.gpu_count) as devices:
                    if devices is None:
                        return False
                    # A process may have exited after recover(), leaving a container.
                    unfinished = await jobs.list_unfinished_jobs(db, excluding_job_id=job.id)
                    if any(set(devices).intersection(item.gpu_devices) for item in unfinished):
                        return False
                    return await self._run(db, job, version, manifest, digest, devices)

    async def _run(self, db, job, version, manifest, digest, devices):
        job_id = job.id
        binary = job.binary_result_id is not None
        result_id = job.binary_result_id if binary else job.result_id
        # Unique names keep a late executor's cleanup away from a replacement run.
        name = "rs-infer-" + uuid4().hex
        jobs.start_job(job, container_name=name, worker_id=self.worker_id, gpu_devices=devices)
        await db.commit()
        self.worker.assign_devices(devices)
        container_cleanup_confirmed = False
        try:
            workspace = await self.worker.materialize(version, name)
            if binary:
                row = await binary_tasks.get_inference_result(db, result_id)
                if (row.model["version_id"], row.model["version"], row.model["threshold"]) != (
                        version.id, manifest.version, manifest.threshold):
                    raise RuntimeFailure("ASSET_CHANGED", "任务与推理模型版本或阈值不一致")
                report = await self.worker.predict_binary(manifest, digest, workspace, name, row.inputs)
            else:
                row = await classification_results.get_inference_result(db, result_id)
                loop = asyncio.get_running_loop()

                def on_inference_started():
                    # Docker polling runs in a worker thread. Commit progress in its own session so polling clients see it.
                    asyncio.run_coroutine_threadsafe(self._mark_inference_started(job_id, name), loop).result()

                report = await self.worker.predict_classification(
                    manifest, digest, workspace, name, job.image_path, row.image_content_sha256,
                    on_inference_started=on_inference_started,
                )
            await self.worker.cleanup_container(name)
            container_cleanup_confirmed = True
            job = await jobs.lock_job(db, job_id, refresh=True)
            if job is None or job.status != "RUNNING" or job.worker_id != self.worker_id or job.container_name != name:
                raise RuntimeFailure("OWNERSHIP_LOST", "推理任务所有权已失效")
            await self.worker.remove_result(result_id, binary=binary)
            if binary:
                artifact = await self.worker.publish_binary(workspace, result_id, report)
                binary_tasks.save_inference_artifact(row, artifact)
            else:
                options = {}
                if job.classification_repair is not None:
                    options = {"keep_classes": row.classes_path, "keep_valid_mask": row.valid_mask_path,
                               "known_areas": row.class_area_m2}
                stored, metadata, areas, detail = await self.worker.publish_classification(workspace, result_id, **options)
                classification_results.save_inference_output(row, stored, metadata, report, areas, detail)
                await classification_results.publish_repaired_references(db, job, row)
            await self.worker.remove_workspace(name)
            job.record_success()
            if not binary:
                for record in await classification_results.pending_job_records(db, job):
                    if record.id != row.id:
                        classification_results.share_inference_output(record, row)
                    classification_results.complete_inference_result(record, job.finished_at)
            await db.commit()
        except (Exception, asyncio.CancelledError) as error:
            cancelled = isinstance(error, asyncio.CancelledError)
            await db.rollback()
            job = await jobs.lock_job(db, job_id, refresh=True)
            # A lost COMMIT acknowledgement may follow this worker's durable success.
            if (job is not None and job.worker_id == self.worker_id and job.container_name == name
                    and job.status == "SUCCEEDED"):
                if cancelled:
                    raise asyncio.CancelledError
                return True
            if job is None or job.worker_id != self.worker_id or job.container_name != name or job.status != "RUNNING":
                # The old executor cannot publish or fail the replacement run.
                cleanup = self.worker.remove_workspace if container_cleanup_confirmed else self.worker.cleanup
                await cleanup(name)
                if cancelled:
                    raise asyncio.CancelledError
                return True
            if cancelled:
                error = RuntimeFailure("WORKER_INTERRUPTED", "Worker 已停止，任务可重新提交")
            try:
                if container_cleanup_confirmed:
                    await self.worker.remove_workspace(name)
                else:
                    await self.worker.cleanup(name)
                await self.worker.remove_result(result_id, binary=binary)
            except Exception as cleanup:
                logger.warning("推理任务清理待恢复 job=%s: %r", job.id, cleanup)
                await self._fail(db, job, error, cleaned=False)
                raise RuntimeFailure("CLEANUP_FAILED", "任务容器或输出未清理，停止消费队列") from cleanup
            await self._fail(db, job, error)
            if cancelled:
                raise asyncio.CancelledError
        finally:
            self.worker.assign_devices(None)
        return True

    async def _mark_inference_started(self, job_id, container_name):
        async with self.sessions() as db:
            if not await jobs.mark_inference_started(db, job_id, worker_id=self.worker_id, container_name=container_name):
                raise RuntimeFailure("OWNERSHIP_LOST", "推理任务所有权已失效")
            await db.commit()

    async def _fail(self, db, job, error, *, cleaned=True):
        binary = job.binary_result_id is not None
        if isinstance(error, RuntimeFailure):
            code = error.code
        elif binary and type(error) in PAIRED_INPUT_FAILURES:
            _, code, _ = PAIRED_INPUT_FAILURES[type(error)]
        elif binary and isinstance(error, BinaryArtifactError):
            code = "OUTPUT_INVALID"
        else:
            code = "WORKER_ERROR"
        message = inference_failure_message(code, binary=binary)
        failure: dict[str, object] = {"code": code, "message": message}
        if binary and code == ALIGNMENT_VALIDATION_FAILED:
            diagnostic = error.alignment_diagnostic if isinstance(error, RuntimeFailure) else None
            if isinstance(error, AlignmentValidationError):
                diagnostic = {"source": error.source, "checks": error.checks}
            failure["alignment"] = diagnostic
            logger.warning("二值对齐校验失败 %s", json.dumps({
                "job_id": job.id, "code": code, "alignment": diagnostic,
            }))
        else:
            logger.warning("推理任务失败 job=%s code=%s: %r", job.id, code, error)
        job.record_failure(failure, cleaned=cleaned)
        if not binary:
            for row in await classification_results.pending_job_records(db, job):
                classification_results.fail_inference_result(row, code + ": " + message)
        await db.commit()
