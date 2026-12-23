class BinaryTaskError(Exception):
    def __init__(self, http_status: int, message: str, *, missing_items: list[dict[str, str]] | None = None, **data):
        super().__init__(message)
        self.status = http_status
        self.data = data
        if missing_items is not None:
            self.data.update(error_code="ARTIFACT_UNAVAILABLE", missing_items=missing_items,
                             status="SUCCEEDED", actions=["check_result"])
