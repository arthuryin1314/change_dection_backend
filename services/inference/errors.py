"""Public messages for inference failures, independent of internal diagnostics."""

from rs_runner import PAIRED_INPUT_FAILURES
from rs_runner.alignment import ALIGNMENT_VALIDATION_FAILED
from utils.web.errors import INTERNAL_ERROR_MESSAGE


FAILURE_MESSAGES = {
    "TIMEOUT": "识别用时过长，请稍后重试",
    "OOM": "识别所需内存不足，请尝试较小的影像，或联系开发人员",
    "NONZERO_EXIT": "模型没能完成识别，请稍后重试",
    "OUTPUT_MISSING": "模型没有生成完整结果，请联系开发人员",
    "CLASS_OUT_OF_RANGE": "模型生成的分类结果无效，请联系开发人员",
    "SPATIAL_METADATA_MISMATCH": "结果与原影像的位置或范围不一致，请联系开发人员",
    "OUTPUT_INVALID": "模型生成的结果无法使用，请联系开发人员",
    "INPUT_CHANGED": "提交后原影像已更新，请重新选择影像再提交",
    "WORKER_INTERRUPTED": "识别中途停止，请稍后重试",
    "CLEANUP_FAILED": "上次处理的临时文件尚未清理，请联系开发人员",
    "IMAGE_MISSING": "所选模型暂时无法运行，请联系开发人员",
    "ASSET_CHANGED": "所选模型的文件发生变化，请联系开发人员",
    "RESOURCE_POLICY": "当前服务器无法满足所选模型的运行要求，请更换模型",
    "ENVIRONMENT_NOT_APPROVED": "当前服务器无法运行所选模型，请联系开发人员",
    "ENGINE_ERROR": INTERNAL_ERROR_MESSAGE,
    "ENGINE_TIMEOUT": INTERNAL_ERROR_MESSAGE,
    "WORKER_ERROR": INTERNAL_ERROR_MESSAGE,
    "OWNERSHIP_LOST": "识别中途停止，请查看原任务状态",
}

_BINARY_FAILURE_MESSAGES = {
    **FAILURE_MESSAGES,
    **{code: message for _, code, message in PAIRED_INPUT_FAILURES.values()},
    "TIMEOUT": "变化检测用时过长，请稍后重试",
    "OOM": "变化检测所需内存不足，请尝试较小的影像，或联系开发人员",
    "NONZERO_EXIT": "模型没能完成变化检测，请稍后重试",
    "WORKER_INTERRUPTED": "变化检测中途停止，请稍后重试",
    "OWNERSHIP_LOST": "变化检测中途停止，请查看原任务状态",
    "IMAGE_CHANGED": "所选模型的运行环境已变化，请联系开发人员",
    ALIGNMENT_VALIDATION_FAILED: "两期影像无法正确对齐，请联系开发人员",
}


def inference_failure_message(code: str, *, binary: bool) -> str:
    messages = _BINARY_FAILURE_MESSAGES if binary else FAILURE_MESSAGES
    return messages.get(code, INTERNAL_ERROR_MESSAGE)


def identification_failure_detail(detail: str | None) -> str | None:
    if detail is None or detail in {"识别结果文件缺失或损坏", "处理进程中断，可重新提交"}:
        return detail
    return inference_failure_message(detail.partition(": ")[0], binary=False)
