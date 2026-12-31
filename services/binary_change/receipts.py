"""Replay an accepted binary submission or explain its recorded rejection."""

from hashlib import sha256
import json
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from crud.binary_change import tasks as task_crud
from crud.inference.jobs import cleanup_is_pending
from crud.model.catalog import get_model_and_version
from crud.personal_tasks.attempts import get_current_attempt
from models.binary_change_results import BinaryChangeRequest, BinaryChangeResult
from models.inference_jobs import InferenceJob
from services.binary_change.errors import BinaryTaskError
from services.image.errors import WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError
from services.image.inputs import PreparedInput, prepare_inputs
from services.model.availability import inspect_version
from services.model.storage import get_model_asset_store


def deleted_request(request_id: UUID) -> BinaryTaskError:
    return BinaryTaskError(410, "这次提交对应的二值检测任务已删除",
                           request_id=str(request_id), error_code="BINARY_REQUEST_DELETED")


def check_fingerprint(receipt: BinaryChangeRequest, fingerprint: str) -> None:
    if receipt.fingerprint is None:
        raise deleted_request(receipt.request_id)
    if receipt.fingerprint != fingerprint:
        raise BinaryTaskError(409, "这次提交编号已用于另一组二值检测输入", request_id=str(receipt.request_id),
                              error_code="REQUEST_ID_CONFLICT")


def source_identity(inputs: tuple[PreparedInput, ...]) -> list[list]:
    return [[source.image_id, source.content_version, source.sha256, source.mask_sha256] for source in inputs]


def binary_result_identity(inputs: list[dict], model: dict) -> str:
    ordered_sources = [(source["id"], source["sha256"], source["mask_sha256"]) for source in inputs]
    values = [*ordered_sources, model["version_id"], model["threshold"]]
    return sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()


def temporarily_rejected(request_id: UUID, *, can_resubmit: bool) -> BinaryTaskError:
    return BinaryTaskError(
        409, ("原提交尚未受理，清理已完成，可以使用原编号补交一次" if can_resubmit else
              "上次执行的临时文件尚未清理，请保留这次提交编号并稍后核对"),
        request_id=str(request_id), error_code="BINARY_REQUEST_NOT_ACCEPTED", resubmission_allowed=can_resubmit,
    )


async def rejection_error(db: AsyncSession, receipt: BinaryChangeRequest, *, verify_inputs: bool) -> BinaryTaskError:
    rejection = receipt.rejection
    assert rejection is not None
    request_id, user_id = receipt.request_id, receipt.user_id
    if "job_id" not in rejection:
        return BinaryTaskError(rejection["status"], rejection["message"], **{
            **rejection["data"], "request_id": str(request_id), "resubmission_allowed": False,
        })
    if await cleanup_is_pending(db, rejection["job_id"]):
        return temporarily_rejected(request_id, can_resubmit=False)

    if verify_inputs:
        sources = rejection["sources"]
        model_id, version_id = rejection["model"]
        exact = rejection["retry"]
        if exact:
            personal = await task_crud.task_for_result(db, user_id, rejection["result_id"], receipt.personal_task_id)
            if personal is None:
                return deleted_request(request_id)
            current = await get_current_attempt(db, personal)
            if current.attempt_no != rejection["attempt_no"] or current.business_id != rejection["result_id"]:
                return BinaryTaskError(409, "此任务已有新的尝试，请核对最新进度", request_id=str(request_id),
                                       error_code="BINARY_ATTEMPT_CHANGED", resubmission_allowed=False)
        try:
            prepared = await prepare_inputs(db, user_id, [source[0] for source in sources],
                                            expected_content_versions=[source[1] for source in sources])
        except (WorkflowNotFoundError, WorkflowInputError, WorkflowConflictError):
            prepared = ()
        model, version = await get_model_and_version(db, model_id, version_id=version_id if exact else None)
        options = await inspect_version(model, version, "change-detection", get_model_asset_store(), exact=exact)
        action = "retry_original" if exact else "new_task"
        if source_identity(prepared) != sources or version is None or version.id != version_id or action not in options.allowed_actions:
            return BinaryTaskError(409, "原提交使用的影像或模型已更新，请核对后新建任务",
                                   request_id=str(request_id), error_code="INPUT_VERSION_UNAVAILABLE",
                                   resubmission_allowed=False)
    return temporarily_rejected(request_id, can_resubmit=True)


async def request_result(
    db: AsyncSession, receipt: BinaryChangeRequest, *, verify_inputs: bool = False,
) -> tuple[BinaryChangeResult, InferenceJob]:
    if receipt.rejection is not None:
        raise await rejection_error(db, receipt, verify_inputs=verify_inputs)
    if receipt.result_id is None:
        raise deleted_request(receipt.request_id)
    task = await task_crud.get_for_owner(db, receipt.user_id, receipt.result_id)
    if task is None:
        raise deleted_request(receipt.request_id)
    return task
