"""Consume pinned inference jobs under shared GPU and per-job ownership locks."""
import asyncio
from datetime import datetime, timezone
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
from models.classification_results import ClassificationResult
from models.inference_jobs import InferenceJob
from models.system_models import SystemModelVersion
from schemas.model_manifest import ModelManifest
from services.classification_generation import _metadata
from utils.classification_storage import AtomicClassificationWriter, RasterGrid
from utils.classification_area import summarize_classification_area_m2
from utils.content_hash import resolve_content_sha256


logger = logging.getLogger(__name__)
FAILURE_MESSAGES = {
    "TIMEOUT": "推理容器超过运行时限", "OOM": "推理容器超过内存限制",
    "NONZERO_EXIT": "推理容器非零退出", "OUTPUT_MISSING": "推理未产生完整分类掩膜",
    "CLASS_OUT_OF_RANGE": "输出类别超出声明范围", "SPATIAL_METADATA_MISMATCH": "输出空间元数据与输入不一致",
    "OUTPUT_INVALID": "推理输出不符合掩膜契约", "INPUT_CHANGED": "提交后的影像内容已改变",
    "WORKER_INTERRUPTED": "推理 Worker 已中断，清理后可重新提交", "CLEANUP_FAILED": "推理容器或输出待清理，请联系管理员",
    "IMAGE_MISSING": "已验证的推理镜像不可用，请联系管理员", "ASSET_CHANGED": "模型资产校验失败，请联系管理员",
    "RESOURCE_POLICY": "模型资源声明超过部署上限", "ENVIRONMENT_NOT_APPROVED": "模型运行环境未获部署批准",
    "ENGINE_ERROR": "容器引擎不可用", "ENGINE_TIMEOUT": "容器引擎响应超时", "WORKER_ERROR": "推理 Worker 执行失败",
    "OWNERSHIP_LOST": "推理任务已由其他 Worker 恢复",
}


class InferenceWorker:
    def __init__(self, sessions, store, runtime, work_root, storage_root, *, gpu_pool=None):
        self.sessions, self.store, self.runtime = sessions, store, runtime
        self.work_root, self.storage_root = Path(work_root).resolve(), Path(storage_root).resolve()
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
                    if job.finished_at is not None or job.status == "QUEUED":
                        continue
                    await self._blocking(self._cleanup, job.container_name)
                    row = await db.get(ClassificationResult, job.result_id)
                    if row.status == "SUCCEEDED":
                        job.status, job.finished_at = "SUCCEEDED", datetime.now(timezone.utc)
                        await db.commit()
                        continue
                    await self._blocking(self._remove_result, job.result_id)
                    await self._fail(db, job, RuntimeFailure("WORKER_INTERRUPTED", "推理 Worker 已中断，容器清理后可重新提交"))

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
                version = await db.get(SystemModelVersion, job.version_id)
                manifest = ModelManifest.model_validate(version.manifest)
                try:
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
        job_id, result_id = job.id, job.result_id
        # Retries use separate container/workspace names. A late old thread
        # cannot remove a replacement run after its DB ownership was lost.
        name = "rs-infer-" + uuid4().hex
        workspace = self.work_root / name
        job.status, job.started_at = "RUNNING", datetime.now(timezone.utc)
        job.container_name, job.worker_id, job.gpu_devices = name, self.worker_id, devices
        await db.commit()
        self.runtime.assigned_devices = devices
        try:
            await self._blocking(self._remove_result, result_id)
            await self._blocking(materialize_assets, self.store, version, workspace)
            row = await db.get(ClassificationResult, result_id)
            source = workspace / "source.tif"
            await self._blocking(shutil.copyfile, job.image_path, source)
            actual = await self._blocking(resolve_content_sha256, source)
            if actual.sha256 != row.image_content_sha256:
                raise RuntimeFailure("INPUT_CHANGED", "提交后的影像内容已改变")
            report, _ = await self._blocking(self.runtime.validate, manifest, digest, workspace, name, source_path=source)
            await self._blocking(self.runtime.cleanup, name)
            job = await db.scalar(select(InferenceJob).where(InferenceJob.id == job_id)
                                  .with_for_update().execution_options(populate_existing=True))
            if job.status != "RUNNING" or job.worker_id != self.worker_id:
                raise RuntimeFailure("OWNERSHIP_LOST", "推理任务所有权已失效")
            stored, metadata = await self._blocking(self._publish, workspace, result_id)
            try:
                areas = await self._blocking(summarize_classification_area_m2, stored.classes_path, stored.valid_mask_path)
                row.class_area_m2, row.area_status, row.area_failure_detail = areas, "SUCCEEDED", None
            except Exception:
                logger.exception("分类面积统计失败 result=%s", result_id)
                row.class_area_m2, row.area_status = None, "FAILED"
                row.area_failure_detail = "面积统计失败，请联系管理员"
            row.area_completed_at = datetime.now(timezone.utc)
            await self._blocking(self._remove_workspace, name)
            job.status, job.finished_at = "SUCCEEDED", datetime.now(timezone.utc)
            row.status, row.completed_at, row.failure_detail = "SUCCEEDED", job.finished_at, None
            row.classes_path, row.valid_mask_path = str(stored.classes_path), str(stored.valid_mask_path)
            row.crs, row.transform = metadata.crs, list(metadata.transform)
            row.raster_width, row.raster_height = metadata.width, metadata.height
            row.resolution, row.bounds = list(metadata.resolution), list(metadata.bounds)
            row.generation_metrics = report
            await db.commit()
        except (Exception, asyncio.CancelledError) as error:
            cancelled = isinstance(error, asyncio.CancelledError)
            await db.rollback()
            job = await db.get(InferenceJob, job_id, populate_existing=True)
            # Lost COMMIT acknowledgement must not overwrite a durable success.
            if job.status == "SUCCEEDED":
                if cancelled:
                    raise asyncio.CancelledError
                return True
            if job.worker_id != self.worker_id or job.status != "RUNNING":
                # A lost lock connection may permit recovery while the old
                # Docker thread finishes. It cannot publish or fail the new run.
                await self._blocking(self._cleanup, name)
                if cancelled:
                    raise asyncio.CancelledError
                return True
            if cancelled:
                error = RuntimeFailure("WORKER_INTERRUPTED", "Worker 已停止，任务可重新提交")
            try:
                await self._blocking(self._cleanup, name)
                await self._blocking(self._remove_result, result_id)
            except Exception as cleanup:
                await self._fail(db, job, RuntimeFailure("CLEANUP_FAILED", str(cleanup)), cleaned=False)
                raise RuntimeFailure("CLEANUP_FAILED", "任务容器或输出未清理，停止消费队列") from cleanup
            await self._fail(db, job, error)
            if cancelled:
                raise asyncio.CancelledError
        finally:
            self.runtime.assigned_devices = None
        return True

    async def _fail(self, db, job, error, *, cleaned=True):
        code = error.code if isinstance(error, RuntimeFailure) else "WORKER_ERROR"
        logger.warning("推理任务失败 job=%s code=%s: %r", job.id, code, error)
        message = FAILURE_MESSAGES.get(code, "推理运行失败，请联系管理员")
        job.failure = {"code": code, "message": message}
        job.status = "TIMEOUT" if code == "TIMEOUT" else "FAILED"
        if cleaned:
            job.finished_at = datetime.now(timezone.utc)
        row = await db.get(ClassificationResult, job.result_id)
        row.status, row.failure_detail, row.completed_at = "FAILED", code + ": " + message, datetime.now(timezone.utc)
        await db.commit()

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

    def _remove_result(self, result_id):
        paths = [self.storage_root / result_id, *self.storage_root.glob(f".{result_id}.*.tmp")]
        for path in paths:
            if path.exists():
                shutil.rmtree(path)

    def _cleanup(self, name):
        if name is not None:
            self.runtime.cleanup(name)
            self._remove_workspace(name)

    _blocking = staticmethod(BuildWorker._blocking)
