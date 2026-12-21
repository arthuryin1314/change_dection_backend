class BinaryTaskError(Exception):
    def __init__(self, status: int, message: str, *, missing_items: list[dict[str, str]] | None = None):
        super().__init__(message)
        self.status = status
        self.missing_items = missing_items
