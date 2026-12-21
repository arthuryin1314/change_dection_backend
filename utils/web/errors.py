class InferenceUnavailableError(RuntimeError):
    error_code = "INFERENCE_UNAVAILABLE"
    message = "推理服务暂不可用"

    def __init__(self):
        super().__init__(self.message)
