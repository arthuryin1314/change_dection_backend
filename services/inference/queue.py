"""Web-side runtime for model resolution and inference queuing."""
import asyncio
from time import monotonic

from crud.accounts.users import get_user_by_id
from crud.identification import results as crud_results
from services.image.errors import WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError
from services.image.inputs import lock_inputs, prepare_inputs
from services.identification.errors import IdentificationConflictError, IdentificationInvalidError, IdentificationNotFoundError
from services.identification.submissions import (
    get_model_version, prepare_classifications, stage_classification,
)
from services.model.availability import VersionAction, inspect_version
from services.model.storage import get_model_asset_store
from utils.web.errors import InferenceUnavailableError


class QueuedInferenceRuntime:
    async def submit(self, db, image_id, model_id, user_id, *, repair_result_id=None):
        try:
            prepared = await prepare_inputs(db, user_id, (image_id,))
            version_id = None
            if repair_result_id is not None:
                original = await crud_results.get_result_by_id(db, repair_result_id, user_id)
                if original is None:
                    raise IdentificationNotFoundError("未找到要补回文件的原识别结果")
                model_snapshot = (original.source_snapshot or {}).get("model", {})
                version_id = model_snapshot.get("version_id")
                if (original.source_image_id != image_id or model_snapshot.get("id") != model_id
                        or version_id is None or original.status != "SUCCEEDED"):
                    raise IdentificationConflictError("无法核实原识别使用的影像和模型版本，请核对历史资料")
            preparation = await prepare_classifications(db, user_id, model_id, prepared, version_id=version_id)
            if await get_user_by_id(db, user_id, lock=True) is None:
                raise IdentificationNotFoundError("未找到当前账号，无法提交识别任务，请重新登录")
            (image,) = await lock_inputs(db, user_id, prepared)
        except WorkflowNotFoundError as exc:
            raise IdentificationNotFoundError(str(exc)) from exc
        except WorkflowInputError as exc:
            raise IdentificationInvalidError(str(exc)) from exc
        except WorkflowConflictError as exc:
            raise IdentificationConflictError(str(exc)) from exc
        model, version = await self.resolve_model(
            db, model_id, version_id=version_id, action="repair_original" if repair_result_id is not None else "new_task",
        )
        await crud_results.lock_classification_staging(db, user_id)
        row, job, _ = await self.stage(
            db, image, model, version, user_id, prepared[0], preparation, repair_result_id=repair_result_id,
        )
        await db.commit()
        return row, job

    async def resolve_model(self, db, model_id, *, version_id=None, action: VersionAction = "new_task"):
        model, version = await get_model_version(db, model_id, version_id=version_id, lock=True)
        if model is None:
            raise IdentificationNotFoundError("未找到所选模型，请重新选择模型")
        decision = await inspect_version(model, version, "land-cover", get_model_asset_store(), exact=version_id is not None)
        rejection = decision.rejection_for(action)
        if rejection is not None:
            if rejection.code == "MODEL_VERSION_INCOMPATIBLE":
                raise IdentificationInvalidError(rejection.message, error_code=rejection.code)
            raise IdentificationConflictError(rejection.message, error_code=rejection.code)
        assert version is not None
        return model, version

    async def stage(self, db, image, model, version, user_id, source, preparation, *, repair_result_id=None):
        return await stage_classification(
            db, image, model, version, user_id, source, preparation, repair_result_id=repair_result_id,
        )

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
