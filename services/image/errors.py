UPLOAD_NOT_FOUND_MESSAGE = "找不到上次的上传记录，请重新选择原文件上传。"


class WorkflowError(Exception):
    def __init__(self, message: str, **data):
        super().__init__(message)
        self.data = data


class WorkflowInputError(WorkflowError, ValueError):
    pass


class WorkflowNotFoundError(WorkflowError, LookupError):
    pass


class WorkflowConflictError(WorkflowError, RuntimeError):
    pass


class WorkflowRecordCorruptError(RuntimeError):
    pass


class UploadBusyError(WorkflowConflictError):
    def __init__(self, upload_id: str):
        super().__init__(
            "这次上传正在处理，请稍等片刻再试。系统不会自动重试这一步。",
            error_code="RESOURCE_BUSY", status="PROCESSING", upload_id=upload_id,
            retryable=True, auto_retry=False, actions=["retry"],
        )
