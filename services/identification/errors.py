class IdentificationError(Exception):
    pass


class IdentificationNotFoundError(IdentificationError):
    pass


class IdentificationConflictError(IdentificationError):
    pass


class IdentificationInvalidError(IdentificationError):
    pass
