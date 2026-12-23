from datetime import datetime, timezone
from ipaddress import IPv4Address, IPv6Address
from math import ceil
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from schemas.accounts.users import (
    ChangePhoneRequest,
    PasswordResetRequest,
    PasswordResetVerifyRequest,
    SmsPhoneRequest,
    UserLoginRequest,
    UserRequest,
    UserUpdatePassword,
    UserUpdateRequest,
)
from config.db_config import get_db
from crud.accounts.users import (
    clear_user_token,
    list_user_accounts,
    promote_user,
    update_user_info as crud_update_user_info,
)
from models.users import User
from services.accounts.account_closure import (
    AccountClosureBlockedError,
    AccountClosureFailedError,
    AccountNotFoundError,
    close_account,
)
from services.accounts import credentials, password_reset, phone_change, registration
from services.accounts.errors import AccountError, AccountFailure
from services.sms.verification import (
    SmsFailure,
    SmsReceipt,
    SmsVerificationError,
    SmsVerificationService,
    source_from_request,
)
from utils.security.get_user_by_token import get_current_user
from utils.web.exception import internal_error_response
from utils.web.response import api_response, success_response

router = APIRouter(prefix='/api/users', tags=['users'])

_SMS_ERRORS = {
    SmsFailure.WAIT: (429, '请等待倒计时结束后重试'),
    SmsFailure.INCORRECT_CODE: (400, '短信验证码不正确'),
    SmsFailure.REAPPLY: (400, '请重新获取短信验证码'),
    SmsFailure.UNAVAILABLE: (503, '短信验证暂时不可用，请稍后重试'),
}

_ACCOUNT_HTTP_ERRORS = {
    AccountFailure.ACCOUNT_NOT_FOUND: (404, '用户不存在'),
    AccountFailure.SESSION_CHANGED: (401, 'token过期或无效'),
    AccountFailure.LOGIN_ACCOUNT_NOT_FOUND: (400, '用户不存在'),
    AccountFailure.LOGIN_PASSWORD_INCORRECT: (400, '密码错误'),
    AccountFailure.OLD_PASSWORD_INCORRECT: (400, '旧密码错误'),
    AccountFailure.INVALID_PHONE: (422, '请输入正确的 11 位手机号'),
    AccountFailure.PHONE_REGISTERED: (409, '手机号已被注册'),
    AccountFailure.CURRENT_PASSWORD_INCORRECT: (400, '当前密码错误'),
    AccountFailure.PHONE_OCCUPIED: (409, '手机号已被占用'),
}

_ACCOUNT_ERROR_FIELDS = {
    AccountFailure.LOGIN_ACCOUNT_NOT_FOUND: 'telNum',
    AccountFailure.LOGIN_PASSWORD_INCORRECT: 'password',
    AccountFailure.OLD_PASSWORD_INCORRECT: 'oldPassword',
    AccountFailure.INVALID_PHONE: 'telNum',
    AccountFailure.PHONE_REGISTERED: 'telNum',
    AccountFailure.CURRENT_PASSWORD_INCORRECT: 'oldPassword',
    AccountFailure.PHONE_OCCUPIED: 'telNum',
}

_REAPPLY = {'error_code': SmsFailure.REAPPLY.value}
_ACCOUNT_RESPONSE_ERRORS = {
    AccountFailure.REGISTRATION_CONFLICT: (409, '用户名或手机号已被注册，请重新获取短信验证码', _REAPPLY),
    AccountFailure.REGISTRATION_FAILED: (500, '注册失败，请重新获取短信验证码', _REAPPLY),
    AccountFailure.PHONE_CHANGE_CONFLICT: (409, '手机号已被占用，请重新获取短信验证码', _REAPPLY),
    AccountFailure.PHONE_CHANGE_FAILED: (500, '换号失败，请重新获取短信验证码', _REAPPLY),
    AccountFailure.RESET_AUTHORIZATION_FAILED: (500, '验证失败，请重新获取短信验证码', _REAPPLY),
    AccountFailure.PASSWORD_RESET_FAILED: (500, '密码保存失败，请稍后重试', None),
}


def _account_error_response(request: Request, exc: AccountError) -> JSONResponse:
    if exc.reason in _ACCOUNT_RESPONSE_ERRORS:
        code, message, data = _ACCOUNT_RESPONSE_ERRORS[exc.reason]
        if code == 500:
            return internal_error_response(request, exc, data=data)
        return api_response(code, message, data)
    code, message = _ACCOUNT_HTTP_ERRORS[exc.reason]
    field = _ACCOUNT_ERROR_FIELDS.get(exc.reason)
    detail = {"message": message, "data": {"field": field}} if field is not None else message
    raise HTTPException(status_code=code, detail=detail) from exc


def _retry_after(retry_at: datetime) -> int:
    return max(0, ceil((retry_at - datetime.now(timezone.utc)).total_seconds()))


def _sms_error_response(exc: SmsVerificationError) -> JSONResponse:
    code, message = _SMS_ERRORS[exc.reason]
    data: dict[str, str | int] = {'error_code': exc.reason.value}
    if exc.retry_at is not None:
        data['retry_after'] = _retry_after(exc.retry_at)
    return api_response(code, message, data)


def _sms_source(request: Request) -> IPv4Address | IPv6Address | None:
    try:
        return source_from_request(request)
    except ValueError:
        return None


def _sms_receipt_response(receipt: SmsReceipt, message: str = '短信验证码已发送') -> JSONResponse:
    return success_response(message=message, data={
        'request_id': receipt.request_id,
        'masked_phone': receipt.masked_phone,
        'sign': receipt.sign,
        'retry_after': _retry_after(receipt.retry_at),
    })


def _user_profile(user: User) -> dict[str, int | str | bool]:
    return {
        'id': user.id,
        'username': user.username,
        'telNum': user.phone,
        'phone_verified': user.phone_verified_at is not None,
        'is_admin': user.is_admin,
    }


async def _require_user_admin(user: Annotated[User, Depends(get_current_user)]) -> None:
    if not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='仅管理员可以管理用户')


@router.get('/manage', summary='查询账号列表', dependencies=[Depends(_require_user_admin)])
async def manage_users(
    db: Annotated[AsyncSession, Depends(get_db)],
    role: Literal['all', 'user', 'admin'] = 'all',
):
    accounts = await list_user_accounts(db, None if role == 'all' else role == 'admin')
    return success_response(message='获取用户列表成功', data=accounts)


@router.post('/{user_id}/promote', summary='升级普通用户为管理员', dependencies=[Depends(_require_user_admin)])
async def promote_user_to_admin(
    user_id: Annotated[int, Path(ge=1, le=2**31 - 1)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    if not await promote_user(db, user_id):
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='用户不存在')
    await db.commit()
    return success_response(message='用户已升级为管理员')


@router.post('/register/sms', summary='发送注册短信验证码')
async def send_registration_sms(
    user_data: SmsPhoneRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> JSONResponse:
    sms: SmsVerificationService = request.app.state.sms_verification
    try:
        receipt = await registration.send_registration_sms(db, sms, user_data.telNum, _sms_source(request))
    except SmsVerificationError as exc:
        return _sms_error_response(exc)
    except AccountError as exc:
        return _account_error_response(request, exc)
    return _sms_receipt_response(receipt)


@router.post('/resetPassword/sms', summary='请求找回密码短信验证码')
async def send_password_reset_sms(
    user_data: SmsPhoneRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> JSONResponse:
    sms: SmsVerificationService = request.app.state.sms_verification
    try:
        receipt = await password_reset.send_password_reset_sms(db, sms, user_data.telNum, _sms_source(request))
    except SmsVerificationError as exc:
        return _sms_error_response(exc)
    except AccountError as exc:
        return _account_error_response(request, exc)
    return _sms_receipt_response(receipt, '短信请求已受理')


@router.post('/resetPassword/verify', summary='核验找回密码短信验证码')
async def verify_password_reset_sms(
    user_data: PasswordResetVerifyRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> JSONResponse:
    sms: SmsVerificationService = request.app.state.sms_verification
    try:
        token = await password_reset.verify_password_reset_sms(db, sms, user_data)
    except SmsVerificationError as exc:
        return _sms_error_response(exc)
    except AccountError as exc:
        return _account_error_response(request, exc)

    response = success_response(message='身份验证成功', data={
        'reset_token': token,
        'expires_in': password_reset.AUTHORIZATION_SECONDS,
    })
    response.headers['Cache-Control'] = 'no-store'
    return response


@router.put('/resetPassword', summary='重置登录密码')
async def reset_password(
    user_data: PasswordResetRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> JSONResponse:
    sms: SmsVerificationService = request.app.state.sms_verification
    try:
        changed = await password_reset.reset_password(db, sms, user_data)
    except SmsVerificationError as exc:
        return _sms_error_response(exc)
    except AccountError as exc:
        return _account_error_response(request, exc)
    if not changed:
        return api_response(400, '新密码不能与旧密码相同', None)
    return success_response(message='密码重置成功，请重新登录')


@router.post('/register', summary='注册用户')
async def register_user(
    user_data: UserRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> JSONResponse:
    sms: SmsVerificationService = request.app.state.sms_verification
    try:
        user, token = await registration.register_account(db, sms, user_data)
    except SmsVerificationError as exc:
        return _sms_error_response(exc)
    except AccountError as exc:
        return _account_error_response(request, exc)

    return success_response(message='注册成功', data={
        'token': token,
        'userInfo': _user_profile(user),
    })


@router.post('/login', summary='用户登录')
async def login_user(form_data: UserLoginRequest, request: Request, db: AsyncSession = Depends(get_db)):
    try:
        user, token = await credentials.login(db, form_data)
    except AccountError as exc:
        return _account_error_response(request, exc)
    return success_response(message='登录成功', data={
        'token': token,
        'userInfo': _user_profile(user),
    })


@router.get('/info', summary='获取用户信息')
async def get_user_info(current_user=Depends(get_current_user)):
    return success_response(message='获取用户信息成功', data=_user_profile(current_user))


@router.put('/updateInfo', summary='更新用户信息')
async def update_user_info(
    user_info: UserUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    new_user = await crud_update_user_info(db, user_info, current_user.id)
    if not new_user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    await db.commit()
    return success_response(message='更新用户信息成功', data=_user_profile(new_user))


@router.post('/changePhone/sms', summary='发送换号短信验证码')
async def send_change_phone_sms(
    user_data: SmsPhoneRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> JSONResponse:
    sms: SmsVerificationService = request.app.state.sms_verification
    try:
        receipt = await phone_change.send_change_phone_sms(db, sms, user_data.telNum, current_user, _sms_source(request))
    except SmsVerificationError as exc:
        return _sms_error_response(exc)
    except AccountError as exc:
        return _account_error_response(request, exc)
    return _sms_receipt_response(receipt)


@router.put('/changePhone', summary='更换登录手机号')
async def change_phone(
    user_data: ChangePhoneRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> JSONResponse:
    sms: SmsVerificationService = request.app.state.sms_verification
    try:
        user = await phone_change.change_phone(db, sms, user_data, current_user)
    except SmsVerificationError as exc:
        return _sms_error_response(exc)
    except AccountError as exc:
        return _account_error_response(request, exc)
    return success_response(message='登录手机号更换成功', data=_user_profile(user))


@router.put('/updatePassword', summary='更新用户密码')
async def update_password(
    pass_form: UserUpdatePassword,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> JSONResponse:
    try:
        await credentials.change_password(db, pass_form, current_user)
    except AccountError as exc:
        return _account_error_response(request, exc)
    return success_response(message='更新密码成功,请重新登录')


@router.post('/logout', summary='退出登录')
async def logout(current_user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    is_logout = await clear_user_token(db, current_user.id)
    if not is_logout:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    await db.commit()
    return success_response(message='退出登录成功')


@router.delete('/deleteUser', summary='注销用户')
async def delete_user(
    current_user=Depends(get_current_user),
    db: AsyncSession = Depends(get_db),
):
    try:
        data = await close_account(db, current_user.id)
    except AccountNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except AccountClosureBlockedError as exc:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail=str(exc)) from exc
    except AccountClosureFailedError as exc:
        raise HTTPException(status_code=status.HTTP_500_INTERNAL_SERVER_ERROR, detail=str(exc)) from exc
    return success_response(message='注销成功', data=data)
