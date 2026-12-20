class WorkflowInputError(ValueError):
    pass


class WorkflowNotFoundError(LookupError):
    pass


class WorkflowConflictError(RuntimeError):
    pass


class WorkflowRecordCorruptError(RuntimeError):
    pass
