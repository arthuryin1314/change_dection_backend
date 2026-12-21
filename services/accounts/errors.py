from enum import Enum, auto


class AccountFailure(Enum):
    ACCOUNT_NOT_FOUND = auto()
    SESSION_CHANGED = auto()
    LOGIN_ACCOUNT_NOT_FOUND = auto()
    LOGIN_PASSWORD_INCORRECT = auto()
    OLD_PASSWORD_INCORRECT = auto()
    INVALID_PHONE = auto()
    PHONE_REGISTERED = auto()
    REGISTRATION_CONFLICT = auto()
    REGISTRATION_FAILED = auto()
    CURRENT_PASSWORD_INCORRECT = auto()
    PHONE_OCCUPIED = auto()
    PHONE_CHANGE_CONFLICT = auto()
    PHONE_CHANGE_FAILED = auto()
    RESET_AUTHORIZATION_FAILED = auto()
    PASSWORD_RESET_FAILED = auto()


class AccountError(Exception):
    def __init__(self, reason: AccountFailure):
        super().__init__(reason.name)
        self.reason = reason
