"""Consume pinned inference jobs under shared GPU and per-job ownership locks."""
import asyncio
from datetime import datetime, timezone
import json
from pathlib import Path
import shutil
import logging
from uuid import uuid4

import numpy as np
import rasterio
from sqlalchemy import select

from model_worker.gpu_queue import GpuPool
from model_worker.runtime import RuntimeFailure
from model_worker.worker import BuildWorker, materialize_assets
from models.binary_change_results import BinaryChangeResult
from models.classification_results import ClassificationResult
from models.inference_jobs import InferenceJob
from models.system_models import SystemModelVersion
from rs_runner import PAIRED_INPUT_FAILURES
from rs_runner.alignment import ALIGNMENT_VALIDATION_FAILED, AlignmentValidationError
from schemas.model_manifest import ModelManifest
from services.binary_artifacts import BinaryArtifactError, persist_binary_artifact
from services.binary_artifacts import binary_storage_root as configured_binary_storage_root
from services.classification_generation import _metadata
from utils.classification_storage import AtomicClassificationWriter, RasterGrid
from utils.classification_area import summarize_classification_area_m2
from utils.content_hash import resolve_content_sha256
from utils.inference_failures import FAILURE_MESSAGES, inference_failure_message


logger = logging.getLogger(__name__)


class InferenceWorker:
    def __init__(self, sessions, store, runtime, work_root, storage_root, *, gpu_pool=None, binary_storage_root=None):
        self.sessions, self.store, self.runtime = sessions, store, runtime
        self.work_root, self.storage_root = Path(work_root).resolve(), Path(storage_root).resolve()
        if binary_storage_root is None:
            binary_storage_root = configured_binary_storage_root()
        self.binary_storage_root = Path(binary_storage_root).resolve()
        self.work_root.mkdir(parents=True, exist_ok=True)
        self.gpu_pool = GpuPool(sessions) if gpu_pool is None else gpu_pool
        self.ownership = GpuPool(sessions)
        self.worker_id = uuid4().hex

    async def recover(self):
        async with self.sessions() as db:
            ids = (await db.scalars(select(InferenceJob.id).where(
                InferenceJob.status != "QUEUED", InferenceJob.finished_at.is_(None),
            ))).all()
        for job_id in ids:
            async with self.ownership.acquire(["job:" + job_id], 1, check_occupancy=False) as owned:
                if owned is None:
                    continue
                async with self.sessions() as db:
                    job = await db.scalar(select(InferenceJob).where(InferenceJob.id == job_id).with_for_update())
                    if job is None or job.finished_at is not None or job.status == "QUEUED":
                        continue
                    if job.binary_result_id is not None:
                        await self._recover_binary(db, job)
                        continue
                    await self._blocking(self._cleanup, job.container_name)
                    row = await db.get(ClassificationResult, job.result_id)
                    if row.status == "SUCCEEDED":
                        job.status, job.finished_at = "SUCCEEDED", datetime.now(timezone.utc)
                        await db.commit()
                        continue
                    await self._blocking(self._remove_result, job.result_id)
                    if job.status in ("FAILED", "TIMEOUT"):
                        job.finished_at, job.version_id = datetime.now(timezone.utc), None
                        await db.commit()
                    else:
                        await self._fail(db, job, RuntimeFailure("WORKER_INTERRUPTED", "推理 Worker 已中断，容器清理后可重新提交"))

    async def _recover_binary(self, db, job):
        interrupted = RuntimeFailure("WORKER_INTERRUPTED", FAILURE_MESSAGES["WORKER_INTERRUPTED"])
        try:
            await self._blocking(self._cleanup, job.container_name)
            if job.status != "SUCCEEDED":
                await self._blocking(self._remove_result, job.binary_result_id, binary=True)
        except Exception:
            if job.status == "RUNNING":
                await self._fail(db, job, interrupted, cleaned=False)
            raise
        if job.status == "SUCCEEDED":
            job.finished_at = datetime.now(timezone.utc)
            await db.commit()
        elif job.status in ("FAILED", "TIMEOUT"):
            job.finished_at, job.version_id = datetime.now(timezone.utc), None
            await db.commit()
        else:
            await self._fail(db, job, interrupted)

    async def run_once(self):
        await self.recover()
        async with self.sessions() as db:
            job = await db.scalar(select(InferenceJob).where(InferenceJob.status == "QUEUED")
                                  .order_by(InferenceJob.created_at, InferenceJob.id).with_for_update(skip_locked=True).limit(1))
            if job is None:
                return False
            async with self.ownership.acquire(["job:" + job.id], 1, check_occupancy=False) as owned:
                if owned is None:
                    return False
                try:
                    version = await db.get(SystemModelVersion, job.version_id)
                    manifest = ModelManifest.model_validate(version.manifest)
                    digest, _ = await self._blocking(self.runtime.prepare_inference, manifest, version.dependency_sha256, version.image_digest)
                    candidates = await self._blocking(self.runtime.gpu_candidates, manifest, digest) if manifest.resources.gpu_count else []
                except Exception as error:
                    await self._fail(db, job, error)
                    return True
                async with self.gpu_pool.acquire(candidates, manifest.resources.gpu_count) as devices:
                    if devices is None:
                        return False
                    # Check again under GPU ownership: a process may have exited
                    # after recover(), leaving a still-running container.
                    unfinished = (await db.scalars(select(InferenceJob).where(
                        InferenceJob.id != job.id, InferenceJob.status != "QUEUED", InferenceJob.finished_at.is_(None),
                    ))).all()
                    if any(set(devices).intersection(item.gpu_devices) for item in unfinished):
                        return False
                    return await self._run(db, job, version, manifest, digest, devices)

    async def _run(self, db, job, version, manifest, digest, devices):
        job_id = job.id
        binary = job.binary_result_id is not None
        result_id = job.binary_result_id if binary else job.result_id
        # Retries use separate container/workspace names. A late old thread
        # cannot remove a replacement run after its DB ownership was lost.
        name = "rs-infer-" + uuid4().hex
        workspace = self.work_root / name
        job.status, job.started_at = "RUNNING", datetime.now(timezone.utc)
        job.container_name, job.worker_id, job.gpu_devices = name, self.worker_id, devices
        await db.commit()
        self.runtime.assigned_devices = devices
        container_cleanup_confirmed = False
        try:
            if not binary:
                await self._blocking(self._remove_result, result_id)
            await self._blocking(materialize_assets, self.store, version, workspace)
            if binary:
                row = await db.get(BinaryChangeResult, result_id)
                if (row.model["version_id"], row.model["version"], row.model["threshold"]) != (
                        version.id, manifest.version, manifest.threshold):
                    raise RuntimeFailure("ASSET_CHANGED", "任务与推理模型版本或阈值不一致")
                sources = await self._blocking(self._stage_binary_inputs, workspace, row.inputs)
                report, _ = await self._blocking(self.runtime.validate, manifest, digest, workspace, name,
                                                 source_paths=sources, cleanup_on_exit=False)
            else:
                row = await db.get(ClassificationResult, result_id)
                source = workspace / "source.tif"
                await self._blocking(shutil.copyfile, job.image_path, source)
                actual = await self._blocking(resolve_content_sha256, source)
                if actual.sha256 != row.image_content_sha256:
                    raise RuntimeFailure("INPUT_CHANGED", FAILURE_MESSAGES["INPUT_CHANGED"])
                report, _ = await self._blocking(self.runtime.validate, manifest, digest, workspace, name,
                                                 source_path=source, cleanup_on_exit=False)
            await self._blocking(self.runtime.cleanup, name)
            container_cleanup_confirmed = True
            job = await db.scalar(select(InferenceJob).where(InferenceJob.id == job_id)
                                  .with_for_update().execution_options(populate_existing=True))
            if job is None or job.status != "RUNNING" or job.worker_id != self.worker_id:
                raise RuntimeFailure("OWNERSHIP_LOST", "推理任务所有权已失效")
            if binary:
                await self._blocking(self._remove_result, result_id, binary=True)
                row.artifact = await self._blocking(persist_binary_artifact, workspace / "output" / "mask.tif",
                                                    self.binary_storage_root, result_id, report=report)
            else:
                await self._publish_classification(workspace, row, report)
            await self._blocking(self._remove_workspace, name)
            job.status, job.finished_at = "SUCCEEDED", datetime.now(timezone.utc)
            if not binary:
                row.status, row.completed_at, row.failure_detail = "SUCCEEDED", job.finished_at, None
            await db.commit()
        except (Exception, asyncio.CancelledError) as error:
            cancelled = isinstance(error, asyncio.CancelledError)
            await db.rollback()
            job = await db.scalar(select(InferenceJob).where(InferenceJob.id == job_id)
                                  .with_for_update().execution_options(populate_existing=True))
            # Lost COMMIT acknowledgement must not overwrite a durable success.
            if job is not None and job.status == "SUCCEEDED":
                if cancelled:
                    raise asyncio.CancelledError
                return True
            if job is None or job.worker_id != self.worker_id or job.status != "RUNNING":
                # A lost lock connection may permit recovery while the old
                # Docker thread finishes. It cannot publish or fail the new run.
                cleanup = self._remove_workspace if container_cleanup_confirmed else self._cleanup
                await self._blocking(cleanup, name)
                if cancelled:
                    raise asyncio.CancelledError
                return True
            if cancelled:
                error = RuntimeFailure("WORKER_INTERRUPTED", "Worker 已停止，任务可重新提交")
            try:
                if container_cleanup_confirmed:
                    await self._blocking(self._remove_workspace, name)
                else:
                    await self._blocking(self._cleanup, name)
                await self._blocking(self._remove_result, result_id, binary=binary)
            except Exception as cleanup:
                logger.warning("推理任务清理待恢复 job=%s: %r", job.id, cleanup)
                await self._fail(db, job, error, cleaned=False)
                raise RuntimeFailure("CLEANUP_FAILED", "任务容器或输出未清理，停止消费队列") from cleanup
            await self._fail(db, job, error)
            if cancelled:
                raise asyncio.CancelledError
        finally:
            self.runtime.assigned_devices = None
        return True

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
        job.failure = failure
        job.status = "TIMEOUT" if code == "TIMEOUT" else "FAILED"
        if cleaned:
            job.finished_at, job.version_id = datetime.now(timezone.utc), None
        if not binary:
            row = await db.get(ClassificationResult, job.result_id)
            row.status, row.failure_detail, row.completed_at = (
                "FAILED", code + ": " + message, datetime.now(timezone.utc),
            )
        await db.commit()

    @staticmethod
    def _stage_binary_inputs(workspace, snapshots):
        sources = []
        for index, snapshot in enumerate(snapshots):
            path = Path(snapshot["path"])
            staged = workspace / f"source-{index}.tif"
            files = [(path, staged, snapshot["sha256"])]
            if snapshot["mask_sha256"] is not None:
                files.append((path.with_name(path.name + ".msk"), staged.with_name(staged.name + ".msk"),
                              snapshot["mask_sha256"]))
            for original, target, sha256 in files:
                try:
                    shutil.copyfile(original, target)
                except FileNotFoundError as error:
                    raise RuntimeFailure("INPUT_CHANGED", FAILURE_MESSAGES["INPUT_CHANGED"]) from error
                if resolve_content_sha256(target).sha256 != sha256:
                    raise RuntimeFailure("INPUT_CHANGED", FAILURE_MESSAGES["INPUT_CHANGED"])
            sources.append(staged)
        return tuple(sources)

    async def _publish_classification(self, workspace, row, report):
        stored, metadata = await self._blocking(self._publish, workspace, row.id)
        try:
            areas = await self._blocking(summarize_classification_area_m2, stored.classes_path, stored.valid_mask_path)
            row.class_area_m2, row.area_status, row.area_failure_detail = areas, "SUCCEEDED", None
        except Exception:
            logger.exception("分类面积统计失败 result=%s", row.id)
            row.class_area_m2, row.area_status = None, "FAILED"
            row.area_failure_detail = "面积统计失败，请联系管理员"
        row.area_completed_at = datetime.now(timezone.utc)
        row.classes_path, row.valid_mask_path = str(stored.classes_path), str(stored.valid_mask_path)
        row.crs, row.transform = metadata.crs, list(metadata.transform)
        row.raster_width, row.raster_height = metadata.width, metadata.height
        row.resolution, row.bounds = list(metadata.resolution), list(metadata.bounds)
        row.generation_metrics = report

    def _publish(self, workspace, result_id):
        with rasterio.open(workspace / "output" / "mask.tif") as source:
            metadata = _metadata(source)
            grid = RasterGrid(source.width, source.height, source.crs, source.transform)
            with AtomicClassificationWriter(self.storage_root, result_id, grid) as writer:
                for _, window in source.block_windows(1):
                    data = source.read(1, window=window)
                    writer.write(window, np.where(data == 255, 0, data), (data != 255).astype(np.uint8))
                stored = writer.finalize()
        return stored, metadata

    def _remove_workspace(self, name):
        path = self.work_root / name
        if path.exists():
            shutil.rmtree(path)

    def _remove_result(self, result_id, *, binary=False):
        root = self.binary_storage_root if binary else self.storage_root
        paths = [root / result_id, *root.glob(f".{result_id}.*.tmp")]
        for path in paths:
            if path.exists():
                shutil.rmtree(path)

    def _cleanup(self, name):
        if name is not None:
            self.runtime.cleanup(name)
            self._remove_workspace(name)

    _blocking = staticmethod(BuildWorker._blocking)
