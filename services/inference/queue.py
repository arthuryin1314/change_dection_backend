"""Web-side runtime for model resolution and inference queuing."""
import asyncio
from datetime import datetime, timezone
from time import monotonic
from uuid import uuid4

from crud.accounts.users import get_user_by_id
from crud.identification import results as crud_results
from crud.inference import jobs as crud_jobs
from crud.model.catalog import lock_model_and_get_version
from schemas.model.manifest import ModelManifest
from services.image.errors import WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError
from services.image.inputs import PreparedInput, lock_inputs, prepare_inputs
from services.identification.errors import IdentificationConflictError, IdentificationInvalidError, IdentificationNotFoundError
from services.identification.identity import ResultIdentity
from utils.web.errors import InferenceUnavailableError
from utils.gis.classification_storage import is_stored_classification_reusable


class QueuedInferenceRuntime:
    async def submit(self, db, image_id, model_id, user_id):
        try:
            prepared = await prepare_inputs(db, user_id, (image_id,))
            if await get_user_by_id(db, user_id, lock=True) is None:
                raise IdentificationNotFoundError("未找到当前账号，无法提交识别任务，请重新登录")
            (image,) = await lock_inputs(db, user_id, prepared)
        except WorkflowNotFoundError as exc:
            raise IdentificationNotFoundError(str(exc)) from exc
        except WorkflowInputError as exc:
            raise IdentificationInvalidError(str(exc)) from exc
        except WorkflowConflictError as exc:
            raise IdentificationConflictError(str(exc)) from exc
        model, version = await self.resolve_model(db, model_id)
        await crud_results.lock_classification_staging(db, user_id)
        row, job, _ = await self.stage(db, image, model, version, user_id, prepared[0])
        await db.commit()
        return row, job

    async def resolve_model(self, db, model_id, *, version_id=None):
        model, version = await lock_model_and_get_version(db, model_id, version_id=version_id)
        if model is None:
            raise IdentificationNotFoundError("未找到所选模型，请重新选择模型")
        if (model.model_type != "land-cover" or version is None or version.model_id != model.id
                or version.status != "AVAILABLE" or version.image_digest is None
                or version.package_sha256 is None or version.manifest is None):
            message = (
                "这个模型暂时没有可用于地物识别的版本，请选择其他可用模型。"
                if version_id is None else "原任务使用的模型版本已不可用。请选择可用的模型后重新检测。"
            )
            raise IdentificationInvalidError(message)
        return model, version

    async def stage(self, db, image, model, version, user_id, source: PreparedInput):
        """Reuse or queue one classification in the caller's transaction."""
        manifest = ModelManifest.model_validate(version.manifest)
        # Immutable package identity covers the entire input/normalization and
        # spatial contract (bands, dtype, size divisor, tile, overlap, mapping).
        parameters = {"tile_size": manifest.tile_size, "overlap": manifest.overlap,
                      "model_version_id": version.id, "package_sha256": version.package_sha256}
        identity = ResultIdentity(user_id, source.sha256, version.weight_sha256, parameters, pipeline_version="rs-runner/v1")
        now, result_id = datetime.now(timezone.utc), uuid4().hex
        snapshot = {
            "image": {"id": image.id, "name": image.image_name},
            "model": {
                "id": model.id, "name": model.model_name, "version_id": version.id, "version": version.version,
                "image_digest": version.image_digest, "code_config_sha256": version.code_config_sha256,
                "weight_sha256": version.weight_sha256, "package_sha256": version.package_sha256,
            },
        }
        row = await crud_results.stage_queued_result(
            db, result_id=result_id, user_id=user_id, image_id=image.id,
            source_snapshot=snapshot, identity_sha256=identity.sha256(), image_content_sha256=source.sha256,
            weight_content_sha256=version.weight_sha256, inference_parameters=parameters,
            classification_scheme_version=identity.classification_scheme_version, pipeline_version=identity.pipeline_version,
            grid_policy_version=identity.grid_policy_version, now=now,
        )
        if row is None:
            raise IdentificationConflictError("识别结果已更新，请核对最新结果后再提交识别任务")
        job = await crud_jobs.get_classification_job(db, row.id)
        if job is None:
            job = crud_jobs.add_job(db, version.id, str(source.path), result_id=row.id)
            return row, job, "CREATED"
        elif job.cleanup_pending:
            raise IdentificationConflictError("上次识别的临时文件尚未清理完，请稍后再识别。若一直无法识别，请联系开发人员。")
        elif job.can_retry or (
            job.status == "SUCCEEDED" and (
                row.status != "SUCCEEDED" or not await asyncio.to_thread(
                    is_stored_classification_reusable, row, verify_pixels=True,
                )
            )
        ):
            job.requeue(version_id=version.id, image_path=str(source.path))
            crud_results.reset_queued_result(row)
            return row, job, "CREATED"
        return row, job, "REUSED" if job.status == "SUCCEEDED" else "WAITING"

    async def wait(self, db, result_id, *, timeout_seconds: float | None = 125):
        deadline = None if timeout_seconds is None else monotonic() + timeout_seconds
        while deadline is None or monotonic() < deadline:
            row = await crud_results.get_inference_result(db, result_id, refresh=True)
            if row is None:
                raise IdentificationNotFoundError("未找到原识别结果，请到“识别历史”核对")
            if row.status == "SUCCEEDED":
                return row
            if row.status == "FAILED":
                detail = row.failure_detail if row.failure_detail is not None else "Unprocessable Entity"
                raise IdentificationInvalidError(detail)
            # Release the transaction and its connection between polls.
            await db.rollback()
            await asyncio.sleep(1 if deadline is None else 0.2)
        raise InferenceUnavailableError()


QUEUED_RUNTIME = QueuedInferenceRuntime()


def get_inference_runtime() -> QueuedInferenceRuntime:
    return QUEUED_RUNTIME
