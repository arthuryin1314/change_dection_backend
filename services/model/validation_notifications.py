"""Admit model validations and publish their operation-specific result snapshots."""
from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import lock_user_admin_status
from crud.model import catalog, validation_operations
from models.system_models import ModelBuildAttempt, ModelValidationOperation, SystemModel, SystemModelVersion
from schemas.notifications.contracts import NotificationTarget
from services.notifications import operations


MODEL_VALIDATION = "model_validation"

_INTERNAL_FAILURES = {"WORKER_ERROR", "CLEANUP_FAILED", "ENGINE_ERROR", "ENGINE_TIMEOUT", "BUILD_POLICY"}
_OUTPUT_FAILURES = {"OUTPUT_INVALID", "SPATIAL_METADATA_MISMATCH", "CLASS_OUT_OF_RANGE"}
_ALIGNMENT_FAILURES = {
    "ALIGNMENT_VALIDATION_FAILED", "NO_SPATIAL_OVERLAP", "NO_COMMON_VALID_PIXELS", "SAME_GRID_REQUIRED",
}
_PUBLIC_FAILURES = {
    "TIMEOUT": "模型验证超时。",
    "OOM": "验证时内存不足。",
    "GPU_UNAVAILABLE": "平台暂时没有可用的显卡。",
    "WORKER_INTERRUPTED": "模型验证中断。可用原模型包重新验证。",
    "NONZERO_EXIT": "模型运行中途退出。",
    "ASSET_MISSING": "平台保存的模型文件缺失，请联系开发人员恢复原文件后重新验证。",
    "ASSET_CHANGED": "平台保存的模型文件与上传时不一致，请联系开发人员。",
    "ENVIRONMENT_NOT_APPROVED": "模型包的运行要求与平台环境不匹配，请联系模型提供方核对。",
    "RESOURCE_POLICY": "模型所需的资源超出平台上限，请联系模型提供方核对。",
    "OUTPUT_MISSING": "模型未生成验证所需的结果图，请联系模型提供方检查。",
}


class ValidationInitiatorMissing(Exception):
    pass


class ValidationInitiatorForbidden(Exception):
    pass


async def lock_validation_initiator(db: AsyncSession, initiator_id: int) -> None:
    is_admin = await lock_user_admin_status(db, initiator_id)
    if is_admin is None:
        raise ValidationInitiatorMissing
    if not is_admin:
        raise ValidationInitiatorForbidden


async def register_validation(
    db: AsyncSession, model: SystemModel, version: SystemModelVersion, initiator_id: int,
) -> None:
    operation_id = await operations.register_operation(db, operation_type=MODEL_VALIDATION, initiator_id=initiator_id)
    validation_operations.add_validation_operation(db, ModelValidationOperation(
        operation_id=operation_id, version_id=version.id, initiator_id=initiator_id, model_name=model.model_name,
    ))


async def record_validation_notification(
    db: AsyncSession, version: SystemModelVersion, attempt: ModelBuildAttempt,
    *, failure: dict[str, str] | None = None,
) -> None:
    accepted = await validation_operations.find_attempt_operation(db, attempt.id)
    # Legacy builds have no acceptance evidence. An empty initiator on a
    # tracked operation means its account was closed after acceptance.
    if accepted is None or accepted.initiator_id is None:
        return
    label = f"{accepted.model_name} {version.version}"
    if failure is None:
        await operations.finish_operation(
            db, operation_type=MODEL_VALIDATION, operation_id=accepted.operation_id, outcome="success",
            title=f"{label} 验证通过，尚未启用", target_id=version.id,
            verified_initiator_id=accepted.initiator_id,
        )
        return

    action = "运行环境准备失败" if attempt.image_digest is None else "验证失败"
    await operations.finish_operation(
        db, operation_type=MODEL_VALIDATION, operation_id=accepted.operation_id, outcome="failed",
        title=f"{label} {action}",
        reason=_public_failure_reason(failure["code"]), target_id=version.id,
        verified_initiator_id=accepted.initiator_id,
    )


def _public_failure_reason(code: str) -> str:
    if code in _INTERNAL_FAILURES:
        return "服务器出现问题，请联系开发人员。"
    if code in {"IMAGE_MISSING", "IMAGE_CHANGED"}:
        return "平台暂时无法提供该模型的运行环境，请联系开发人员。"
    if code in _OUTPUT_FAILURES:
        return "模型生成的结果图无法读取或不符合要求，请联系模型提供方检查。"
    if code in _ALIGNMENT_FAILURES:
        return "模型未能按要求处理两期测试影像，请联系模型提供方检查。"
    return _PUBLIC_FAILURES.get(code, "暂时无法确认失败原因，请联系开发人员。")


def can_view_validation_notification(is_admin: bool) -> bool:
    return is_admin


async def resolve_validation_notification(db: AsyncSession, version_id: int, _user_id: int) -> NotificationTarget:
    version = await catalog.get_version(db, version_id)
    if version is None:
        return NotificationTarget(status="deleted")
    return NotificationTarget(status="available", model_id=version.model_id, version_id=version.id)
