INTERNAL_ERROR_MESSAGE = "服务器出现问题，请联系开发人员"


class InferenceUnavailableError(RuntimeError):
    error_code = "INFERENCE_UNAVAILABLE"
    message = "推理服务暂不可用"

    def __init__(self):
        super().__init__(self.message)
