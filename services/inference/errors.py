"""Public messages for inference failures, independent of internal diagnostics."""

from rs_runner import PAIRED_INPUT_FAILURES
from rs_runner.alignment import ALIGNMENT_VALIDATION_FAILED


FAILURE_MESSAGES = {
    "TIMEOUT": "推理容器超过运行时限", "OOM": "推理容器超过内存限制",
    "NONZERO_EXIT": "推理容器非零退出", "OUTPUT_MISSING": "推理未产生完整分类掩膜",
    "CLASS_OUT_OF_RANGE": "输出类别超出声明范围", "SPATIAL_METADATA_MISMATCH": "输出空间元数据与输入不一致",
    "OUTPUT_INVALID": "推理输出不符合掩膜契约", "INPUT_CHANGED": "提交后的影像内容已改变",
    "WORKER_INTERRUPTED": "推理 Worker 已中断，清理后可重新提交", "CLEANUP_FAILED": "推理容器或输出待清理，请联系管理员",
    "IMAGE_MISSING": "已验证的推理镜像不可用，请联系管理员", "ASSET_CHANGED": "模型资产校验失败，请联系管理员",
    "RESOURCE_POLICY": "模型资源声明超过部署上限", "ENVIRONMENT_NOT_APPROVED": "模型运行环境未获部署批准",
    "ENGINE_ERROR": "容器引擎不可用", "ENGINE_TIMEOUT": "容器引擎响应超时", "WORKER_ERROR": "推理 Worker 执行失败",
    "OWNERSHIP_LOST": "推理任务所有权已失效",
}

_BINARY_FAILURE_MESSAGES = {
    **FAILURE_MESSAGES,
    **{code: message for _, code, message in PAIRED_INPUT_FAILURES.values()},
    "OUTPUT_MISSING": "推理未产生完整的二值变化栅格",
    "ENVIRONMENT_NOT_APPROVED": "当前服务未配置该模型所需运行环境，请联系管理员",
    "IMAGE_MISSING": "当前服务缺少该模型所需运行镜像，请联系管理员",
    "IMAGE_CHANGED": "当前服务的模型运行镜像与已验证版本不一致，请联系管理员",
    ALIGNMENT_VALIDATION_FAILED: "两期影像对齐校验失败，请联系管理员",
}


def inference_failure_message(code: str, *, binary: bool) -> str:
    messages = _BINARY_FAILURE_MESSAGES if binary else FAILURE_MESSAGES
    return messages.get(code, "推理运行失败，请联系管理员")
