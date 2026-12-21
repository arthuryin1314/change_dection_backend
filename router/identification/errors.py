from typing import NoReturn

from fastapi import HTTPException

from services.identification.errors import (
    IdentificationConflictError,
    IdentificationError,
    IdentificationInvalidError,
    IdentificationNotFoundError,
)


_ERROR_STATUS = {
    IdentificationNotFoundError: 404,
    IdentificationConflictError: 409,
    IdentificationInvalidError: 422,
}


def raise_http_error(exc: IdentificationError) -> NoReturn:
    raise HTTPException(_ERROR_STATUS[type(exc)], str(exc)) from exc
