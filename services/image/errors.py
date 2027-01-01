UPLOAD_NOT_FOUND_MESSAGE = "找不到上次的上传记录，请重新选择原文件上传。"
IMAGE_NOT_FOUND_MESSAGE = "未找到所选影像，请刷新影像列表后重新选择"
IMAGE_FILE_UNAVAILABLE_MESSAGE = "系统无法读取已保存的影像源文件，请联系开发人员"


class WorkflowError(Exception):
    def __init__(self, message: str, **data):
        super().__init__(message)
        self.data = data


class WorkflowInputError(WorkflowError, ValueError):
    pass


class WorkflowInputFileMissingError(WorkflowInputError):
    pass


class UploadFileMismatchError(WorkflowInputError):
    def __init__(self):
        super().__init__(
            "收到的影像和所选文件不一致，请重新选择并上传影像",
            field="imageFile", error_code="UPLOAD_FILE_MISMATCH",
        )


class WorkflowNotFoundError(WorkflowError, LookupError):
    pass


class WorkflowConflictError(WorkflowError, RuntimeError):
    pass


class WorkflowSessionExpired(WorkflowError):
    pass


class WorkflowRecordCorruptError(RuntimeError):
    pass


class UploadBusyError(WorkflowConflictError):
    def __init__(self, upload_id: str):
        super().__init__(
            "系统还在处理这次上传，不会自动重试。请稍后核对上传状态再继续。",
            error_code="RESOURCE_BUSY", status="PROCESSING", upload_id=upload_id,
            retryable=True, auto_retry=False, actions=["retry"],
        )
