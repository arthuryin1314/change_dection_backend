class IdentificationError(Exception):
    def __init__(self, message: str, **data):
        super().__init__(message)
        self.data = data


class IdentificationNotFoundError(IdentificationError):
    pass


class IdentificationConflictError(IdentificationError):
    pass


class IdentificationInvalidError(IdentificationError):
    pass


class IdentificationBusyError(IdentificationConflictError):
    def __init__(self, message: str, **data):
        super().__init__(
            f"{message}，请稍后再试。系统不会自动重试这一步。",
            error_code="RESOURCE_BUSY", retryable=True, auto_retry=False, actions=["retry"], **data,
        )


class IdentificationInternalError(IdentificationError):
    pass
