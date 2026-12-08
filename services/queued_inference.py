"""Web-side runtime: resolve catalog data and enqueue; never import Docker/model code."""
import asyncio
from datetime import datetime, timezone
from pathlib import Path
from time import monotonic
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert

from crud import images as crud_images
from models.classification_results import ClassificationResult
from models.inference_jobs import InferenceJob
from models.system_models import SystemModel, SystemModelVersion
from schemas.model_manifest import ModelManifest
from services.identification_results import ResultIdentity
from services.inference_runtime import InferenceUnavailableError, UnavailableInferenceRuntime
from utils.classification_storage import is_stored_classification_reusable
from utils.content_hash import resolve_content_sha256
from utils.result_source import result_source_snapshot


class QueuedInferenceRuntime(UnavailableInferenceRuntime):
    uses_model_registry = True

    def ensure_available(self):
        # Queue submission remains available while the independently deployed
        # worker is offline. Synchronous preview has a bounded wait below.
        pass

    async def submit(self, db, image_id, model_id, user_id):
        image = await crud_images.get_image_by_id(db, image_id, user_id)
        if image is None:
            raise HTTPException(404, "影像不存在")
        model, version = await self.resolve_model(db, model_id)
        row, job = await self.stage(db, image, model, version, user_id)
        await db.commit()
        return row, job

    async def resolve_model(self, db, model_id, *, version_id=None):
        model = await db.scalar(select(SystemModel).where(SystemModel.id == model_id).with_for_update())
        if model is None:
            raise HTTPException(404, "模型不存在")
        selected_version = model.production_version_id if version_id is None else version_id
        version = await db.get(SystemModelVersion, selected_version) if selected_version is not None else None
        if (model.model_type != "land-cover" or version is None or version.model_id != model.id
                or version.status != "AVAILABLE" or version.image_digest is None
                or version.package_sha256 is None or version.manifest is None):
            message = (
                "该模型没有可调用的地物识别生产版本"
                if version_id is None else "原任务的地物识别版本已不可用"
            )
            raise HTTPException(422, message)
        return model, version

    async def stage(self, db, image, model, version, user_id):
        """Reuse or queue one classification in the caller's transaction."""
        if not image.img_path or not Path(image.img_path).is_file():
            raise HTTPException(422, "影像源文件不存在或不可访问")
        manifest = ModelManifest.model_validate(version.manifest)
        image_hash = await asyncio.to_thread(resolve_content_sha256, image.img_path)
        # Immutable package identity covers the entire input/normalization and
        # spatial contract (bands, dtype, size divisor, tile, overlap, mapping).
        parameters = {"tile_size": manifest.tile_size, "overlap": manifest.overlap,
                      "model_version_id": version.id, "package_sha256": version.package_sha256}
        identity = ResultIdentity(user_id, image_hash.sha256, version.weight_sha256, parameters, pipeline_version="rs-runner/v1")
        now, result_id = datetime.now(timezone.utc), uuid4().hex
        snapshot = result_source_snapshot(image.id, image.image_name, model.id, model.model_name)
        snapshot["model"]["version_id"] = version.id
        snapshot["model"]["version"] = version.version
        snapshot["model"].update(image_digest=version.image_digest,
                                  code_config_sha256=version.code_config_sha256,
                                  weight_sha256=version.weight_sha256,
                                  package_sha256=version.package_sha256)
        await db.execute(insert(ClassificationResult).values(
            id=result_id, user_id=user_id, source_image_id=image.id, source_model_id=None,
            source_snapshot=snapshot, identity_sha256=identity.sha256(), image_content_sha256=image_hash.sha256,
            weight_content_sha256=version.weight_sha256, inference_parameters=parameters,
            classification_scheme_version=identity.classification_scheme_version, pipeline_version=identity.pipeline_version,
            grid_policy_version=identity.grid_policy_version, status="PROCESSING", started_at=now, heartbeat_at=now,
            lease_owner="inference-queue", lease_expires_at=None,
        ).on_conflict_do_nothing(index_elements=["user_id", "identity_sha256"]))
        row = await db.scalar(select(ClassificationResult).where(
            ClassificationResult.user_id == user_id, ClassificationResult.identity_sha256 == identity.sha256(),
        ).with_for_update())
        job = await db.scalar(select(InferenceJob).where(InferenceJob.result_id == row.id))
        if job is None:
            job = InferenceJob(id=uuid4().hex, result_id=row.id, version_id=version.id,
                               image_path=str(Path(image.img_path).resolve()), status="QUEUED")
            db.add(job)
        elif job.status in ("FAILED", "TIMEOUT") and job.finished_at is not None:
            # Worker cleanup must be confirmed before a failed job can retry.
            job.version_id = version.id
            self._requeue(row, job, image.img_path)
        elif job.status in ("FAILED", "TIMEOUT"):
            raise HTTPException(409, "上次推理任务尚未完成清理，请等待 Worker 恢复后重试")
        elif job.status == "SUCCEEDED":
            if row.status != "SUCCEEDED" or not await asyncio.to_thread(
                is_stored_classification_reusable, row, verify_pixels=True,
            ):
                self._requeue(row, job, image.img_path)
        return row, job

    @staticmethod
    def _requeue(row, job, image_path):
        job.status, job.failure, job.started_at, job.finished_at = "QUEUED", None, None, None
        job.image_path = str(Path(image_path).resolve())
        row.status, row.failure_detail, row.completed_at = "PROCESSING", None, None
        row.area_status, row.class_area_m2, row.area_completed_at, row.area_failure_detail = "NOT_COMPUTED", None, None, None

    async def wait(self, db, result_id, *, timeout_seconds: float | None = 125):
        deadline = None if timeout_seconds is None else monotonic() + timeout_seconds
        while deadline is None or monotonic() < deadline:
            row = await db.get(ClassificationResult, result_id, populate_existing=True)
            if row is None:
                raise HTTPException(404, "识别结果不存在")
            if row.status == "SUCCEEDED":
                return row
            if row.status == "FAILED":
                raise HTTPException(422, row.failure_detail)
            # Release the transaction and its connection between polls.
            await db.rollback()
            await asyncio.sleep(1 if deadline is None else 0.2)
        raise InferenceUnavailableError()


QUEUED_RUNTIME = QueuedInferenceRuntime()
