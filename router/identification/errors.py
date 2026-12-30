from typing import NoReturn

from fastapi import HTTPException

from services.identification.errors import (
    IdentificationBusyError,
    IdentificationConflictError,
    IdentificationError,
    IdentificationInternalError,
    IdentificationInvalidError,
    IdentificationNotFoundError,
)


_ERROR_STATUS = {
    IdentificationNotFoundError: 404,
    IdentificationConflictError: 409,
    IdentificationBusyError: 409,
    IdentificationInvalidError: 422,
    IdentificationInternalError: 500,
}


def raise_http_error(exc: IdentificationError, *, headers: dict[str, str] | None = None) -> NoReturn:
    detail = {"message": str(exc), "data": exc.data} if exc.data else str(exc)
    raise HTTPException(_ERROR_STATUS[type(exc)], detail, headers=headers) from exc
