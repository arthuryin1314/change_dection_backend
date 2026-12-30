"""Administrator-facing progress for model package validation."""
from datetime import datetime, timezone

from models.system_models import ModelBuildAttempt, SystemModel, SystemModelVersion
from schemas.model.contracts import (
    ModelValidationFailure, ModelValidationPhase, ModelValidationProgress, ModelValidationStep,
    ModelValidationWaiting, ModelValidationWaitingCode, ModelVersionProgressSummary,
    ModelVersionSummary, PublicModelVersionSummary,
)
from services.model import availability
from services.model.storage import ModelAssetStore


WAITING_MESSAGES: dict[ModelValidationWaitingCode, tuple[str, bool]] = {
    "BUILD_QUEUE": ("模型包已受理，系统会自动开始准备运行环境。", True),
    "BUILD_CLEANUP_PENDING": ("有待清理的验证环境阻塞了队列，请联系开发人员恢复验证服务。", False),
    "GPU_REQUIREMENTS": ("满足架构、驱动及空闲显存要求的 GPU 数量不足。资源满足要求后会自动继续。", True),
    "GPU_BUSY": ("符合要求的 GPU 正被其他任务占用。资源空闲后会自动继续。", True),
}

LEGACY_PHASES: dict[str, ModelValidationPhase] = {
    "BUILDING": "PREPARING", "BUILD_FAILED": "PREPARING",
    "VALIDATING": "VALIDATING", "VALIDATION_FAILED": "VALIDATING",
    "AVAILABLE": "COMPLETED", "OFFLINE": "COMPLETED",
}

FAILURE_MESSAGES = {
    "CLEANUP_FAILED": "未能完成验证环境的清理。",
    "WORKER_ERROR": "验证服务执行出错。",
    "NONZERO_EXIT": "模型试跑异常退出。请核对模型的加载和推理代码。",
    "OUTPUT_MISSING": "验证未生成可用的 mask.tif（GeoTIFF）。请核对推理输出。",
    "OUTPUT_INVALID": "无法读取验证输出的 mask.tif，或输出不符合要求。请核对输出尺寸、波段、数据类型和有效像元。",
}


def update_attempt_progress(
    attempt: ModelBuildAttempt, phase: ModelValidationPhase | None, *, now: datetime,
    waiting: ModelValidationWaitingCode | None = None,
) -> bool:
    previous = attempt.progress
    if previous is None and phase is None:
        return False
    stamp = now.isoformat()
    steps = list(previous["steps"]) if previous is not None else []
    if steps and steps[-1]["phase"] == phase:
        if previous is not None and previous["waiting"] == waiting:
            return False
    else:
        if steps:
            steps[-1] = {**steps[-1], "finished_at": stamp}
        if phase is not None:
            steps.append({"phase": phase, "started_at": stamp, "finished_at": None})
    attempt.progress = {"steps": steps, "waiting": waiting, "updated_at": stamp}
    return True


def waiting_summary(code: ModelValidationWaitingCode) -> ModelValidationWaiting:
    message, auto_continue = WAITING_MESSAGES[code]
    return ModelValidationWaiting(code=code, message=message, auto_continue=auto_continue)


def summarize_attempt(
    version: SystemModelVersion, attempt: ModelBuildAttempt | None, *, cleanup_pending: bool, can_retry: bool,
) -> ModelValidationProgress | None:
    if version.status == "UPLOADING":
        if version.package_sha256 is None:
            return None
        return ModelValidationProgress(
            phase="QUEUED", state="WAITING",
            waiting=waiting_summary("BUILD_CLEANUP_PENDING" if cleanup_pending else "BUILD_QUEUE"),
        )

    phase = LEGACY_PHASES[version.status]
    progress = ModelValidationProgress(phase=phase, state="RUNNING")
    if attempt is not None:
        progress.attempt_id = attempt.id
        progress.updated_at = attempt.finished_at or attempt.started_at
        if attempt.progress is not None:
            now = datetime.now(timezone.utc)
            progress.updated_at = attempt.finished_at or datetime.fromisoformat(attempt.progress["updated_at"])
            for step in attempt.progress["steps"]:
                started = datetime.fromisoformat(step["started_at"])
                finished = datetime.fromisoformat(step["finished_at"]) if step["finished_at"] is not None else None
                progress.steps.append(ModelValidationStep(
                    phase=step["phase"], state="COMPLETED" if finished is not None else "RUNNING",
                    started_at=started, finished_at=finished, elapsed_seconds=max(0, ((finished or now) - started).total_seconds()),
                ))
            progress.phase = progress.steps[-1].phase
            if waiting := attempt.progress["waiting"]:
                progress.state = progress.steps[-1].state = "WAITING"
                progress.waiting = waiting_summary(waiting)

    if version.status in ("AVAILABLE", "OFFLINE"):
        progress.phase = progress.state = "COMPLETED"
    elif version.status in ("BUILD_FAILED", "VALIDATION_FAILED"):
        progress.state = "FAILED"
        if progress.steps:
            progress.steps[-1].state = "FAILED"
        failure = attempt.failure if attempt is not None else None
        code = failure["code"] if failure is not None else "VALIDATION_FAILED"
        message = failure["message"] if failure is not None else "此版本的验证失败，未保存具体原因。"
        message = FAILURE_MESSAGES.get(code, message)
        if attempt is not None and attempt.finished_at is None:
            next_action = "请联系开发人员清理上次验证环境，清理完成后可用原模型包重新验证。"
        elif code in ("ASSET_MISSING", "ASSET_CHANGED"):
            next_action = "请先联系开发人员恢复原模型文件，再重新验证。若修改了模型包内容，请上传新版本。"
        elif code == "IMAGE_CHANGED":
            next_action = "请联系开发人员恢复原运行镜像，再重新验证。"
        elif code == "RESOURCE_POLICY":
            next_action = "请降低模型包的资源申请并上传新版本。若需保留原申请，请联系开发人员核对平台配额，调整后可重新验证原包。"
        elif can_retry:
            next_action = "处理失败原因后可点“重新验证”，使用原模型包继续。"
        else:
            next_action = "请核对模型包，或联系开发人员检查验证服务。"
        progress.failure = ModelValidationFailure(code=code, message=message, next_action=next_action)
    return progress


async def summarize_version(
    model: SystemModel, version: SystemModelVersion, store: ModelAssetStore, *, can_manage: bool,
    attempt: ModelBuildAttempt | None, cleanup_pending: bool,
) -> ModelVersionProgressSummary | PublicModelVersionSummary:
    summary = await availability.summarize_version(model, version, store, can_manage=can_manage)
    if not isinstance(summary, ModelVersionSummary):
        return summary

    can_retry = (version.status in ("BUILD_FAILED", "VALIDATION_FAILED") and version.package_sha256 is not None
                 and (attempt is None or attempt.finished_at is not None))
    if can_retry:
        summary.allowed_actions.append("retry_validation")
    progress = summarize_attempt(version, attempt, cleanup_pending=cleanup_pending, can_retry=can_retry)
    return ModelVersionProgressSummary(**summary.model_dump(), validation_progress=progress)
