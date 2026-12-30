from typing import cast

from sqlalchemy.ext.asyncio import AsyncSession

from models.classification_results import ClassificationResult
from models.inference_jobs import InferenceJob
from services.image.errors import WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError
from services.image.inputs import prepare_inputs
from services.model.task_versions import task_model_versions


ORIGINAL_UNAVAILABLE = "原影像文件已不可用，无法重试"
ORIGINAL_CHANGED = "原任务使用的影像内容已更新，请核对新影像后新建任务"
CLEANUP_PENDING = "原识别任务的临时文件尚未清理，请稍后核对"


async def failed_identification_options(
    db: AsyncSession, user_id: int, row: ClassificationResult, job: InferenceJob | None, *, legacy_unverified: bool,
) -> dict:
    reference = row.source_snapshot or {}
    image_id = cast(int | None, row.source_image_id)
    image_sha256 = row.image_content_sha256
    mask_sha256 = row.inference_parameters.get("mask_sha256")
    cleanup_pending = job is not None and not job.can_retry
    model, current_model, decision = await task_model_versions(db, reference.get("model", {}), "land-cover")
    input_unavailable = None
    if image_id is None:
        input_unavailable = ORIGINAL_UNAVAILABLE
    else:
        try:
            (source,) = await prepare_inputs(
                db, user_id, (image_id,), expected_content_versions=(reference.get("image_content_version"),),
            )
            if source.sha256 != image_sha256 or source.mask_sha256 != mask_sha256:
                input_unavailable = ORIGINAL_CHANGED
        except WorkflowConflictError:
            input_unavailable = ORIGINAL_CHANGED
        except (WorkflowNotFoundError, WorkflowInputError):
            input_unavailable = ORIGINAL_UNAVAILABLE
    unavailable = input_unavailable
    if unavailable is None:
        if decision is None or legacy_unverified:
            unavailable = "无法核实原识别任务的模型版本，请选择当前版本新建任务"
        else:
            rejection = decision.rejection_for("retry_original")
            if rejection is not None:
                unavailable = rejection.message
            elif cleanup_pending:
                unavailable = CLEANUP_PENDING
    return {
        "model": model, "current_model": current_model, "retryable": unavailable is None,
        "retry_unavailable_reason": unavailable, "input_unavailable_reason": input_unavailable,
    }
