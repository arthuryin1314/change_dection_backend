"""Web-side runtime for model resolution and inference queuing."""
import asyncio
from time import monotonic
from typing import cast

from crud.identification import results as crud_results
from crud.model.catalog import get_model_and_version
from crud.personal_tasks.attempts import find_identification_attempt
from services.identification import admission
from services.identification.errors import IdentificationConflictError, IdentificationInvalidError, IdentificationNotFoundError
from services.identification.submissions import StagedClassification, stage_classification
from services.model.availability import VersionAction, assess_version, recheck_version
from services.model.storage import get_model_asset_store
from utils.web.errors import InferenceUnavailableError


class QueuedInferenceRuntime:
    async def submit(self, db, image_id, model_id, user_id, *, repair_result_id=None, selection=None):
        return await admission.submit(
            db, self, image_id, model_id, user_id, repair_result_id=repair_result_id, selection=selection,
        )

    async def resolve_model(self, db, model_id, preparation, *, version_id=None, action: VersionAction = "new_task"):
        model, version = await get_model_and_version(db, model_id, version_id=version_id, lock_for_admission=True)
        if model is None and version_id is None:
            raise IdentificationNotFoundError("未找到所选模型，请重新选择模型")
        if version is not None and version.id != preparation.version_id:
            decision = assess_version(model, version, "land-cover", exact=version_id is not None)
            if decision.allowed_actions:
                raise IdentificationConflictError("模型版本已更新，请核对后重新提交", error_code="INPUT_VERSION_UNAVAILABLE")
        else:
            decision = await recheck_version(
                model, version, "land-cover", get_model_asset_store(), preparation.model_assets, exact=version_id is not None,
            )
        rejection = decision.rejection_for(action)
        if rejection is not None:
            if rejection.code == "MODEL_VERSION_INCOMPATIBLE":
                raise IdentificationInvalidError(rejection.message, error_code=rejection.code)
            raise IdentificationConflictError(rejection.message, error_code=rejection.code)
        assert model is not None and version is not None
        return model, version

    async def stage(
        self, db, image, model, version, user_id, source, preparation, *, repair_result_id=None, for_identification=False,
    ) -> StagedClassification:
        return await stage_classification(
            db, image, model, version, user_id, source, preparation, repair_result_id=repair_result_id,
            for_identification=for_identification,
        )

    async def wait(self, db, result_id, *, timeout_seconds: float | None = 125):
        deadline = None if timeout_seconds is None else monotonic() + timeout_seconds
        while deadline is None or monotonic() < deadline:
            row = await crud_results.get_inference_result(db, result_id, refresh=True)
            if row is None:
                raise IdentificationNotFoundError("未找到原识别结果，请到“识别历史”核对")
            attempt = await find_identification_attempt(db, cast(int, row.user_id), result_id)
            if row.status == "CANCELLED" or (attempt is not None and attempt.status == "CANCELLED"):
                raise IdentificationConflictError("识别任务已取消，如需识别请新建任务", error_code="TASK_CANCELLED")
            status = attempt.status if attempt is not None else row.status
            if status == "STOPPING":
                raise IdentificationConflictError("识别任务正在停止，请在任务列表查看进度", error_code="TASK_STOPPING")
            if status == "STOPPED":
                raise IdentificationConflictError("识别任务已停止，如需识别请新建任务", error_code="TASK_STOPPED")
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
