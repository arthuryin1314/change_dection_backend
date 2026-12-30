from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated

from fastapi import APIRouter, Depends, FastAPI, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession

from config.db_config import get_db
from router.accounts.responses import account_error_response, user_profile
from schemas.accounts.users import UserLoginRequest
from services.accounts import credentials
from services.accounts.errors import AccountError
from utils.security.browser_session import rotate_browser_session
from utils.web.response import success_response


ACCOUNTS_PREFIX = '/api/users'
router = APIRouter()


@asynccontextmanager
async def login_threads(app: FastAPI) -> AsyncIterator[None]:
    async with credentials.login_password_threads() as executor:
        app.state.login_password_executor = executor
        try:
            yield
        finally:
            del app.state.login_password_executor


@router.post('/login', summary='用户登录')
async def login_user(
    form_data: UserLoginRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> JSONResponse:
    try:
        user, token = await credentials.login(
            db, form_data, password_executor=getattr(request.app.state, 'login_password_executor', None),
        )
    except AccountError as exc:
        return account_error_response(request, exc)
    response = success_response(message='登录成功', data={
        'token': token,
        'userInfo': user_profile(user),
    })
    rotate_browser_session(response, secure=request.url.scheme == "https")
    return response
