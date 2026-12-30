"""Public messages for inference failures, independent of internal diagnostics."""

from rs_runner import PAIRED_INPUT_FAILURES
from rs_runner.alignment import ALIGNMENT_VALIDATION_FAILED
_INFERENCE_ERROR_MESSAGE = "系统无法正常运行模型，请联系开发人员"


FAILURE_MESSAGES = {
    "TIMEOUT": "地物识别超时，请稍后重新识别",
    "OOM": "地物识别内存不足，请换用较小的影像或其他模型",
    "NONZERO_EXIT": "模型运行中断，未完成识别。请稍后重新识别，若仍失败可换用其他模型",
    "OUTPUT_MISSING": "模型未生成完整结果，请换用其他可用模型",
    "CLASS_OUT_OF_RANGE": "模型输出的类别编号超出支持范围，请换用其他可用模型",
    "SPATIAL_METADATA_MISMATCH": "结果与原影像的位置或范围不符，无法使用。请联系开发人员",
    "OUTPUT_INVALID": "模型输出格式不符合要求，无法使用。请换用其他可用模型",
    "INPUT_CHANGED": "提交后原影像已更新，请重新选择影像再提交",
    "WORKER_INTERRUPTED": "地物识别已中断，请稍后重新识别",
    "CLEANUP_FAILED": "系统未能清理上次任务的临时文件，请联系开发人员",
    "IMAGE_MISSING": "所选模型的运行环境不可用，请联系开发人员",
    "ASSET_CHANGED": "系统保存的模型文件与原文件不一致，模型无法运行。请联系开发人员",
    "RESOURCE_POLICY": "所选模型需要的资源超出平台上限，请换用其他模型",
    "ENVIRONMENT_NOT_APPROVED": "平台没有匹配的可用运行环境，所选模型无法运行。请联系开发人员",
    "ENGINE_ERROR": _INFERENCE_ERROR_MESSAGE,
    "ENGINE_TIMEOUT": _INFERENCE_ERROR_MESSAGE,
    "WORKER_ERROR": _INFERENCE_ERROR_MESSAGE,
    "OWNERSHIP_LOST": "地物识别中断，请先核对原任务状态，避免重复提交",
}

_BINARY_FAILURE_MESSAGES = {
    **FAILURE_MESSAGES,
    **{code: message for _, code, message in PAIRED_INPUT_FAILURES.values()},
    "TIMEOUT": "变化检测超时，请查看任务详情中可用的重试或新建操作",
    "OOM": "变化检测内存不足，请换用较小的影像或其他模型",
    "NONZERO_EXIT": "模型运行中断，未完成变化检测。请查看任务详情中可用的重试或新建操作",
    "WORKER_INTERRUPTED": "变化检测已中断，请查看任务详情中可用的重试或新建操作",
    "OWNERSHIP_LOST": "变化检测中断，请先核对原任务状态，避免重复提交",
    "IMAGE_CHANGED": "所选模型的运行环境已变化，暂时无法检测。请联系开发人员",
    ALIGNMENT_VALIDATION_FAILED: "所选模型未能正确对齐两期影像，请换用其他可用的二值检测模型",
}


def inference_failure_message(code: str, *, binary: bool) -> str:
    messages = _BINARY_FAILURE_MESSAGES if binary else FAILURE_MESSAGES
    return messages.get(code, _INFERENCE_ERROR_MESSAGE)


def identification_failure_detail(detail: str | None) -> str | None:
    if detail is None:
        return detail
    if detail in {"识别结果文件缺失或损坏", "已保存的识别结果文件缺失或损坏，请联系开发人员"}:
        return "已保存的识别结果文件缺失或损坏，请联系开发人员"
    if detail in {"PROCESSING_INTERRUPTED", "处理进程中断，可重新提交"}:
        return "地物识别已中断，可以重新提交识别任务"
    return inference_failure_message(detail.partition(": ")[0], binary=False)
