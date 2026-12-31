"""Coordinate job ownership, recovery, and outcome transactions for the worker."""
import asyncio
from datetime import datetime, timezone
import json
import logging
from uuid import uuid4

from sqlalchemy.exc import DBAPIError

from crud.binary_change import repairs as binary_repairs, tasks as binary_tasks
from crud.identification import results as classification_results
from crud.inference import jobs
from crud.model.catalog import get_version
from crud.notifications.operations import lock_recipient
from model_worker.runtime import RuntimeFailure
from rs_runner import PAIRED_INPUT_FAILURES
from rs_runner.alignment import ALIGNMENT_VALIDATION_FAILED, AlignmentValidationError
from schemas.model.manifest import ModelManifest
from services.binary_change.artifacts import BinaryArtifactError
from services.binary_change.receipts import binary_result_identity
from services.binary_change.repair_artifacts import BinaryRepairArtifactError
from services.inference.errors import inference_failure_message
from services.personal_tasks.attempts import record_inference_outcome


logger = logging.getLogger(__name__)
ENGINE_UNCERTAIN = {"ENGINE_ERROR", "ENGINE_TIMEOUT", "CLEANUP_FAILED"}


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
                    await self._recover_job(db, job)

    async def _recover_job(self, db, job):
        job_id, name = job.id, job.container_name
        if job.status == "STOPPING":
            await self._finish_stop(db, job)
            return
        if job.status == "SUCCEEDED":
            if job.runtime_identity is None or job.runtime_identity["work_root"] == str(self.worker.work_root):
                await self._finish_publication(db, job)
            return

        stage = job.last_execution_stage or job.execution_stage
        if not job.has_failed and job.worker_id != self.worker_id:
            job.worker_id = self.worker_id
            job.execution_stage = "RECOVERING"
            await db.commit()
        try:
            version = await get_version(db, job.version_id)
            manifest = ModelManifest.model_validate(version.manifest)
            row = None if job.has_failed else await self._result(db, job, version, manifest)
            if job.has_failed:
                # Failure is durable. Keep the per-job advisory lock during
                # cleanup without blocking a business stop waiting for release.
                await db.commit()
            state = await self.worker.inspect_attempt(job, version)
            if not job.has_failed and job.runtime_identity is None and state is not None:
                job = await self._lock_recovering_attempt(db, job_id, name)
                if job is None:
                    return
                job.runtime_identity = await self._identify_attempt(row)
                job.runtime_identity["container_id"] = state["container_id"]
                await db.commit()
        except (OSError, RuntimeFailure, ValueError, KeyError, IndexError, TypeError) as error:
            await self._pending_verification(db, job, error)
            return

        if job.has_failed:
            # An earlier execution already recorded its failure and authorized cleanup.
            if state is not None:
                if not await self._remove_container(db, job, state, force=True):
                    return
            elif job.runtime_identity is None:
                await self.worker.cleanup(name)
            await self._finish_publication(db, job)
            return

        if job.runtime_identity is None:
            await self._pending_verification(db, job, "原执行实例缺少可核验记录")
            return
        status = state["Status"] if state is not None else "absent"
        if status in {"running", "paused", "restarting"}:
            job = await self._lock_recovering_attempt(db, job_id, name)
            if job is None:
                return
            started = (job.binary_result_id is not None or job.binary_repair_id is not None
                       or stage == "INFERENCING" or self.worker.inference_started(name))
            job.execution_stage = "INFERENCING" if started else "PREPARING"
            job.last_execution_stage = job.execution_stage
            await db.commit()
            return
        if status not in {"absent", "created", "exited", "dead"}:
            await self._pending_verification(db, job, status)
            return

        try:
            report = await self._recover_report(job, row, manifest, state)
        except RuntimeFailure as error:
            if error.code == "OWNERSHIP_LOST":
                await self._pending_verification(db, job, error)
                return
            job = await self._lock_recovering_attempt(db, job_id, name)
            if job is None:
                return
            if not await self._remove_container(db, job, state):
                return
            if not await self._remove_workspace(db, job):
                return
            await self._fail(db, job, error)
            return
        except OSError as error:
            await self._pending_verification(db, job, error)
            return

        job = await self._lock_recovering_attempt(db, job_id, name)
        if job is None:
            return
        if report is not None and "validated_output_sha256" not in job.runtime_identity:
            await self._checkpoint_output(db, job, await self.worker.output_sha256(job.container_name))
            job = await self._lock_recovering_attempt(db, job_id, name)
            if job is None:
                return
        if not await self._remove_container(db, job, state):
            return
        if report is not None:
            try:
                await self._publish(db, job, row, name, report)
            except BinaryRepairArtifactError as error:
                await db.rollback()
                job = await self._lock_recovering_attempt(db, job_id, name)
                if job is not None and await self._remove_workspace(db, job):
                    await self._fail(db, job, error)
            except (OSError, RuntimeFailure, BinaryArtifactError) as error:
                await db.rollback()
                job = await self._lock_recovering_attempt(db, job_id, name)
                if job is not None:
                    await self._pending_verification(db, job, error)
            return

        if not await self._remove_workspace(db, job):
            return
        logger.info("已确认原推理中断并续排 job=%s container=%s gpu=%s", job.id, name, job.gpu_devices)
        job.requeue(version_id=job.version_id, image_path=job.image_path, preserve_started_at=True)
        await db.commit()

    async def _lock_recovering_attempt(self, db, job_id, name):
        job = await jobs.lock_job(db, job_id, refresh=True)
        if job is not None and job.status == "RUNNING" and job.worker_id == self.worker_id and job.container_name == name:
            return job
        return None

    async def _recover_report(self, job, row, manifest, state):
        expected = job.runtime_identity.get("validated_output_sha256")
        exited = state is not None and state["Status"] == "exited"
        if exited:
            if state["OOMKilled"] or state["ExitCode"] not in (0, 137, 143):
                self.worker.check_container_exit(manifest, state)
        if expected is None and (not exited or state["ExitCode"] != 0):
            return None
        if expected is not None and await self.worker.output_sha256(job.container_name) != expected:
            raise RuntimeFailure("OWNERSHIP_LOST", "原推理输出与已核验结果不一致")
        return await self.worker.recover_report(job, row, manifest)

    async def _pending_verification(self, db, job, reason):
        logger.warning("原推理待核对 job=%s container=%s gpu=%s: %r", job.id, job.container_name, job.gpu_devices, reason)
        if job.status == "RUNNING" and job.execution_stage != "RECOVERING":
            current = await self._lock_recovering_attempt(db, job.id, job.container_name)
            if current is not None and current.execution_stage != "RECOVERING":
                current.execution_stage = "RECOVERING"
                await db.commit()

    async def _remove_container(self, db, job, state, *, force=False):
        if state is None:
            return True
        try:
            await self.worker.remove_inspected_container(state["container_id"], force=force)
        except (OSError, RuntimeFailure) as error:
            await self._pending_verification(db, job, error)
            return False
        return True

    async def _remove_workspace(self, db, job):
        if job.container_name is None:
            return True
        try:
            await self._remove_output_staging(job, scope="published" if job.status == "SUCCEEDED" else "attempt")
            await self.worker.remove_workspace(job.container_name)
        except (OSError, RuntimeFailure) as error:
            await self._pending_verification(db, job, error)
            return False
        return True

    async def _remove_output_staging(self, job, *, scope="worker"):
        if job.binary_repair_id is not None:
            await self.worker.remove_binary_repair_staging(job.container_name)
        else:
            await self.worker.remove_output_staging(job.container_name, job.result_id, job.binary_result_id, scope=scope)

    async def _finish_stop(self, db, job):
        try:
            version = await get_version(db, job.version_id)
            # The per-job advisory lock owns cleanup. Keep the durable STOPPING row
            # visible to readers while Docker or the filesystem is slow.
            await db.commit()
            await self.worker.stop_attempt(job, version)
        except (OSError, RuntimeFailure, ValueError, KeyError, IndexError, TypeError) as error:
            await self._pending_verification(db, job, error)
            return
        current = await self._lock_for_outcome(db, job)
        if current is None:
            return
        from services.personal_tasks.stops import confirm_inference_release

        finished_at = datetime.now(timezone.utc)
        current.record_stopped(finished_at)
        await confirm_inference_release(db, current, finished_at)
        await db.commit()
        logger.info("已停止推理并确认资源释放 job=%s container=%s gpu=%s",
                    current.id, current.container_name, current.gpu_devices)

    async def run_once(self):
        await self.recover()
        async with self.sessions() as db:
            job = await jobs.lock_next_queued_job(db)
            if job is None:
                return False
            async with self.ownership.acquire(["job:" + job.id], 1, check_occupancy=False) as owned:
                if owned is None:
                    return False
                repair_claim = self._attempt_claim(job) if job.binary_repair_id is not None else None
                job_id = job.id
                try:
                    if repair_claim is not None:
                        # Preparing Docker can take time. Deletion may cancel a queued repair in the meantime.
                        await db.commit()
                    version = await get_version(db, job.version_id)
                    manifest = ModelManifest.model_validate(version.manifest)
                    digest, candidates = await self.worker.prepare(version, manifest)
                    row = await self._result(db, job, version, manifest)
                    identity = await self._identify_attempt(row)
                except (OSError, RuntimeFailure) as error:
                    if isinstance(error, RuntimeFailure) and error.code not in ENGINE_UNCERTAIN:
                        await self._fail(db, job, error)
                        return True
                    logger.warning("推理环境暂时不可用 job=%s: %r", job_id, error)
                    return False
                except DBAPIError:
                    raise
                except Exception as error:
                    await self._fail(db, job, error)
                    return True
                async with self.gpu_pool.acquire(candidates, manifest.resources.gpu_count,
                                                 request=("inference", job.created_at)) as devices:
                    if devices is None:
                        return False
                    if repair_claim is not None:
                        job = await jobs.lock_job(db, job_id, refresh=True)
                        if job is None or self._attempt_claim(job) != repair_claim:
                            return True
                    # A process may have exited after recover(), leaving a container.
                    unfinished = await jobs.list_unfinished_jobs(db, excluding_job_id=job.id)
                    if any(set(devices).intersection(item.gpu_devices) for item in unfinished):
                        return False
                    return await self._run(db, job, row, identity, version, manifest, digest, devices)

    async def _run(self, db, job, row, identity, version, manifest, digest, devices):
        job_id = job.id
        binary_repair = job.binary_repair_id is not None
        binary = job.binary_result_id is not None or binary_repair
        # Unique names keep a late executor's cleanup away from a replacement run.
        name = "rs-infer-" + uuid4().hex
        jobs.start_job(job, container_name=name, worker_id=self.worker_id, gpu_devices=devices, runtime_identity=identity)
        await db.commit()
        self.worker.assign_devices(devices)
        container_cleanup_confirmed = False
        inference_verified = False
        try:
            await self._check_attempt_running(job_id, name)
            workspace = await self.worker.materialize(version, name)
            await self._check_attempt_running(job_id, name)
            loop = asyncio.get_running_loop()

            def on_container_created(container_id):
                # Once created, recheck the durable claim before Docker can start this container.
                asyncio.run_coroutine_threadsafe(self._bind_container(job_id, name, container_id), loop).result()

            def check_stopped():
                asyncio.run_coroutine_threadsafe(self._check_attempt_running(job_id, name), loop).result()

            callbacks = {"on_container_created": on_container_created,
                         "check_stopped": check_stopped} if identity is not None else {}
            if binary:
                report = await self.worker.predict_binary(manifest, digest, workspace, name, row.inputs, **callbacks)
            else:
                def on_inference_started():
                    # Docker polling runs in a worker thread. Commit progress in its own session so polling clients see it.
                    asyncio.run_coroutine_threadsafe(self._mark_inference_started(job_id, name), loop).result()

                report = await self.worker.predict_classification(
                    manifest, digest, workspace, name, job.image_path, row.image_content_sha256,
                    mask_sha256=row.inference_parameters.get("mask_sha256"),
                    on_inference_started=on_inference_started, **callbacks,
                )
            inference_verified = True
            sha256 = await self.worker.output_sha256(name) if identity is not None else None
            job = await jobs.lock_job(db, job_id, refresh=True)
            if job is None or job.status != "RUNNING" or job.worker_id != self.worker_id or job.container_name != name:
                raise RuntimeFailure("OWNERSHIP_LOST", "推理任务所有权已失效")
            if identity is not None:
                await self._checkpoint_output(db, job, sha256)
            await self.worker.cleanup_container(name)
            container_cleanup_confirmed = True
            await self._publish(db, job, row, name, report)
        except (Exception, asyncio.CancelledError) as error:
            cancelled = isinstance(error, asyncio.CancelledError)
            await db.rollback()
            job = await jobs.lock_job(db, job_id, refresh=True)
            if (job is not None and job.worker_id == self.worker_id and job.container_name == name
                    and job.status == "STOPPING"):
                await self._finish_stop(db, job)
                if cancelled:
                    raise asyncio.CancelledError
                return True
            # A lost COMMIT acknowledgement may follow this worker's durable success.
            if (job is not None and job.worker_id == self.worker_id and job.container_name == name
                    and job.status == "SUCCEEDED"):
                if cancelled:
                    raise asyncio.CancelledError
                return True
            if job is None or job.worker_id != self.worker_id or job.container_name != name or job.status != "RUNNING":
                # The replacement may be following this same container.
                if job is None or job.container_name != name:
                    if binary_repair:
                        await self.worker.remove_binary_repair_staging(name)
                    cleanup = self.worker.remove_workspace if container_cleanup_confirmed else self.worker.cleanup
                    await cleanup(name)
                if cancelled:
                    raise asyncio.CancelledError
                return True
            if identity is not None and (cancelled or
                    isinstance(error, RuntimeFailure) and error.code in ENGINE_UNCERTAIN
                    or inference_verified and not isinstance(error, (BinaryArtifactError, *PAIRED_INPUT_FAILURES))):
                await self._pending_verification(db, job, error)
                if cancelled:
                    raise asyncio.CancelledError
                return True
            if cancelled:
                error = RuntimeFailure("WORKER_INTERRUPTED", "Worker 已停止，任务可重新提交")
            try:
                await self._remove_output_staging(job)
                if container_cleanup_confirmed:
                    await self.worker.remove_workspace(name)
                else:
                    await self.worker.cleanup(name)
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

    async def _identify_attempt(self, row):
        identity = await self.worker.runtime_identity()
        if identity is not None:
            identity.update(user_id=row.user_id, result_identity=row.identity_sha256)
        return identity

    async def _checkpoint_output(self, db, job, sha256):
        job.runtime_identity = {**job.runtime_identity, "validated_output_sha256": sha256}
        await db.commit()

    async def _bind_container(self, job_id, name, container_id):
        async with self.sessions() as db:
            job = await jobs.lock_job(db, job_id)
            if job is None or job.status != "RUNNING" or job.worker_id != self.worker_id or job.container_name != name:
                raise RuntimeFailure("OWNERSHIP_LOST", "推理任务所有权已失效")
            job.runtime_identity = {**job.runtime_identity, "container_id": container_id}
            await db.commit()

    async def _check_attempt_running(self, job_id, name):
        async with self.sessions() as db:
            status = await jobs.get_attempt_status(db, job_id, worker_id=self.worker_id, container_name=name)
        if status == "STOPPING":
            raise RuntimeFailure("STOP_REQUESTED", "已收到推理停止请求")
        if status != "RUNNING":
            raise RuntimeFailure("OWNERSHIP_LOST", "推理任务所有权已失效")

    @staticmethod
    async def _result(db, job, version, manifest):
        if job.binary_repair_id is not None:
            repair = await binary_repairs.get_repair(db, job.binary_repair_id)
            assert repair is not None
            row = await binary_tasks.get_inference_result(db, repair.result_id)
            if row is None or row.user_id != repair.user_id or row.succeeded_at is None:
                raise RuntimeFailure("OWNERSHIP_LOST", "原二值成果已无法访问")
            model = row.model
            pinned = {
                "id": version.model_id, "version_id": version.id, "version": manifest.version,
                "threshold": manifest.threshold, "package_sha256": version.package_sha256,
                "weight_sha256": version.weight_sha256, "code_config_sha256": version.code_config_sha256,
                "image_digest": version.image_digest,
            }
            if any(pinned[key] is None or model.get(key) != pinned[key] for key in pinned):
                raise RuntimeFailure("ASSET_CHANGED", "原推理模型版本、阈值或文件已改变")
            if (len(row.inputs) != 2 or row.inputs[0]["path"] != job.image_path
                    or binary_result_identity(row.inputs, model) != row.identity_sha256):
                raise RuntimeFailure("INPUT_CHANGED", "原推理影像身份或前后期顺序已改变")
        elif job.binary_result_id is not None:
            row = await binary_tasks.get_inference_result(db, job.binary_result_id)
            model = row.model
            if (model["version_id"], model["version"], model["threshold"]) != (
                    version.id, manifest.version, manifest.threshold):
                raise RuntimeFailure("ASSET_CHANGED", "任务与推理模型版本或阈值不一致")
        else:
            row = await classification_results.get_inference_result(db, job.result_id)
            model = row.source_snapshot.get("model", {}) if row.source_snapshot is not None else {}
            if (row.weight_content_sha256 != version.weight_sha256
                    or model.get("version_id", version.id) != version.id
                    or model.get("package_sha256", version.package_sha256) != version.package_sha256):
                raise RuntimeFailure("ASSET_CHANGED", "任务与推理模型版本或权重不一致")
        identity = job.runtime_identity
        if identity is not None and (row.user_id, row.identity_sha256) != (identity["user_id"], identity["result_identity"]):
            raise RuntimeFailure("OWNERSHIP_LOST", "原作业的结果归属或输入身份已改变")
        return row

    async def _publish(self, db, job, row, name, report):
        if job.binary_repair_id is not None:
            await self._publish_binary_repair(db, job, row, name, report)
            return
        job_id, expected, owner_id = job.id, self._attempt_claim(job), row.user_id
        result_id, binary_result_id = job.result_id, job.binary_result_id
        binary = binary_result_id is not None
        options = {}
        if job.classification_repair is not None:
            options = {"keep_classes": row.classes_path, "keep_valid_mask": row.valid_mask_path,
                       "known_areas": row.class_area_m2}
        already_published_binary = binary and row.succeeded_at is not None
        workspace = self.worker.work_root / name
        # Raster IO and area calculation can take time. Only the final rename and
        # outcome transaction need the account and job row locks.
        await db.rollback()
        artifact = None
        if binary:
            if not already_published_binary:
                artifact = await self.worker.publish_binary(workspace, binary_result_id, report)
        else:
            stored, metadata, areas, detail = await self.worker.publish_classification(workspace, result_id, **options)

        job = await self._lock_for_claim(db, owner_id, job_id, expected)
        if job is None:
            await db.rollback()
            await self.worker.remove_output_staging(name, result_id, binary_result_id)
            raise RuntimeFailure("OWNERSHIP_LOST", "推理任务所有权已失效")
        if binary:
            if artifact is not None:
                row = await binary_tasks.get_inference_result(db, binary_result_id)
                await self.worker.promote_binary(name, binary_result_id)
                binary_tasks.save_inference_artifact(row, artifact)
                row.succeeded_at = datetime.now(timezone.utc)
        else:
            row = await classification_results.get_inference_result(db, result_id)
            stored = await self.worker.promote_classification(name, stored, result_id)
            classification_results.save_inference_output(row, stored, metadata, report, areas, detail)
            await classification_results.publish_repaired_references(db, job, row)
            completed_at = datetime.now(timezone.utc)
            for record in await classification_results.pending_job_records(db, job):
                if record.id != row.id:
                    classification_results.share_inference_output(record, row)
                classification_results.complete_inference_result(record, completed_at)
        job.record_success(cleaned=False)
        await record_inference_outcome(db, job)
        await db.commit()
        await self._finish_publication(db, job)

    async def _publish_binary_repair(self, db, job, row, name, report):
        job_id, claim, repair_id = job.id, self._attempt_claim(job), job.binary_repair_id
        result_id, user_id, expected, identity = row.id, row.user_id, row.artifact, row.identity_sha256
        await db.rollback()
        prepared = await self.worker.prepare_binary_repair(self.worker.work_root / name, result_id, report, expected)

        # Take the same lock order as deletion. Only the final rename and outcome
        # write run under these locks, after verifying the staged bytes and grid.
        if not await lock_recipient(db, user_id):
            raise RuntimeFailure("OWNERSHIP_LOST", "原二值成果已无法访问")
        row = await binary_tasks.get_inference_result(db, result_id, lock=True)
        job = await jobs.lock_job(db, job_id, refresh=True)
        if (row is None or row.user_id != user_id or row.succeeded_at is None
                or job is None or self._attempt_claim(job) != claim):
            raise RuntimeFailure("OWNERSHIP_LOST", "原二值成果已无法访问或修复作业已结束")
        if row.identity_sha256 != identity or row.artifact != expected:
            raise BinaryRepairArtifactError("BINARY_REPAIR_RECHECK", "原成果的校验资料已改变，请重新核对",
                                            prepared.comparison)
        repair = await binary_repairs.get_repair(db, repair_id)
        assert repair is not None
        repair.comparison = {**prepared.comparison, "published": prepared.publish()}
        job.record_success(cleaned=False)
        await record_inference_outcome(db, job)
        await db.commit()
        await self._finish_publication(db, job)

    @staticmethod
    def _attempt_claim(job):
        return (job.status, job.worker_id, job.container_name, job.version_id,
                job.result_id, job.binary_result_id, job.binary_repair_id)

    async def _lock_for_outcome(self, db, job):
        if job.binary_repair_id is not None:
            result = await binary_repairs.get_repair(db, job.binary_repair_id)
        elif job.binary_result_id is not None:
            result = await binary_tasks.get_inference_result(db, job.binary_result_id)
        else:
            result = await classification_results.get_inference_result(db, job.result_id)
        assert result is not None
        owner_id = result.user_id
        job_id = job.id
        expected = self._attempt_claim(job)
        # Keep the per-job advisory lock while releasing this read transaction.
        # Acceptance locks account before job. Take the same order for terminal publication.
        await db.rollback()
        return await self._lock_for_claim(db, owner_id, job_id, expected)

    async def _lock_for_claim(self, db, owner_id, job_id, expected):
        if not await lock_recipient(db, owner_id):
            return None
        current = await jobs.lock_job(db, job_id, refresh=True)
        return current if current is not None and self._attempt_claim(current) == expected else None

    async def _finish_publication(self, db, job):
        if not await self._remove_workspace(db, job):
            return
        if job.has_failed:
            job = await self._lock_for_outcome(db, job)
            if job is None:
                return
            from services.personal_tasks.stops import confirm_inference_release

            job.finish_cleanup()
            await confirm_inference_release(db, job, job.finished_at)
        else:
            job.finish_cleanup()
        await db.commit()

    async def _mark_inference_started(self, job_id, container_name):
        async with self.sessions() as db:
            if not await jobs.mark_inference_started(db, job_id, worker_id=self.worker_id, container_name=container_name):
                raise RuntimeFailure("OWNERSHIP_LOST", "推理任务所有权已失效")
            await db.commit()

    async def _fail(self, db, job, error, *, cleaned=True):
        binary_repair = job.binary_repair_id is not None
        binary = job.binary_result_id is not None or binary_repair
        if isinstance(error, RuntimeFailure):
            code = error.code
        elif isinstance(error, BinaryRepairArtifactError):
            code = error.code
        elif binary and type(error) in PAIRED_INPUT_FAILURES:
            _, code, _ = PAIRED_INPUT_FAILURES[type(error)]
        elif binary and isinstance(error, BinaryArtifactError):
            code = "OUTPUT_INVALID"
        else:
            code = "WORKER_ERROR"
        message = inference_failure_message(code, binary=binary, binary_repair=binary_repair)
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
        job = await self._lock_for_outcome(db, job)
        if job is None:
            return
        if binary_repair and isinstance(error, BinaryRepairArtifactError) and error.comparison is not None:
            repair = await binary_repairs.get_repair(db, job.binary_repair_id)
            assert repair is not None
            repair.comparison = error.comparison
        job.record_failure(failure, cleaned=cleaned)
        if not binary:
            for row in await classification_results.pending_job_records(db, job):
                classification_results.fail_inference_result(row, code + ": " + message)
        await record_inference_outcome(db, job)
        await db.commit()
