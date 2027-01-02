from datetime import datetime, timezone
from ipaddress import IPv4Address, IPv6Address
from math import ceil
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from fastapi.responses import JSONResponse
from sqlalchemy.ext.asyncio import AsyncSession
from starlette import status

from schemas.accounts.users import (
    AccountClosureRequest,
    ChangePhoneRequest,
    PasswordResetRequest,
    PasswordResetVerifyRequest,
    SmsPhoneRequest,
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
from router.accounts.login import ACCOUNTS_PREFIX, router as login_router
from router.accounts.responses import account_error_response, user_profile
from services.accounts.account_closure import (
    AccountClosureConflictError,
    AccountClosureFailedError,
    AccountNotFoundError,
    AccountSessionExpiredError,
    close_account,
    preview_account_closure,
)
from services.accounts import credentials, password_reset, phone_change, registration
from services.accounts.errors import AccountError
from services.sms.verification import (
    SmsFailure,
    SmsReceipt,
    SmsVerificationError,
    SmsVerificationService,
    source_from_request,
)
from utils.security.browser_session import rotate_browser_session
from utils.security.get_user_by_token import get_current_user
from utils.web.exception import internal_error_response
from utils.web.response import api_response, success_response

router = APIRouter(prefix=ACCOUNTS_PREFIX, tags=['users'])

_SMS_ERRORS = {
    SmsFailure.WAIT: (429, '请等倒计时结束后再获取验证码'),
    SmsFailure.INCORRECT_CODE: (400, '短信验证码不正确'),
    SmsFailure.REAPPLY: (400, '请重新获取短信验证码'),
    SmsFailure.UNAVAILABLE: (503, '短信验证暂时不可用，请稍后重试'),
}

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


async def _require_user_admin(user: Annotated[User, Depends(get_current_user)]) -> None:
    if not user.is_admin:
        raise HTTPException(status_code=status.HTTP_403_FORBIDDEN, detail='当前账号无管理员权限，无法查看用户列表或授权其他用户')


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
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail='未找到要授权的账号，请重新加载用户列表核对')
    await db.commit()
    return success_response(message='已为该用户开通管理员权限，可管理模型并给其他用户开通同样的权限')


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
        return account_error_response(request, exc)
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
        return account_error_response(request, exc)
    return _sms_receipt_response(receipt, '已收到发送验证码的请求，请留意短信')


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
        return account_error_response(request, exc)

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
        return account_error_response(request, exc)
    if not changed:
        raise HTTPException(
            status_code=status.HTTP_400_BAD_REQUEST,
            detail={'message': '新密码不能与旧密码相同', 'data': {'field': 'password'}},
        )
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
        return account_error_response(request, exc)

    response = success_response(message='注册成功', data={
        'token': token,
        'userInfo': user_profile(user),
    })
    rotate_browser_session(response, secure=request.url.scheme == "https")
    return response


router.include_router(login_router)


@router.get('/info', summary='获取用户信息')
async def get_user_info(current_user=Depends(get_current_user)):
    return success_response(message='获取用户信息成功', data=user_profile(current_user))


@router.put('/updateInfo', summary='更新用户信息')
async def update_user_info(
    user_info: UserUpdateRequest,
    db: AsyncSession = Depends(get_db),
    current_user=Depends(get_current_user),
):
    new_user = await crud_update_user_info(db, user_info, current_user.id)
    if not new_user:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="未找到要修改的账号，无法保存资料")
    await db.commit()
    return success_response(message='更新用户信息成功', data=user_profile(new_user))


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
        return account_error_response(request, exc)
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
        return account_error_response(request, exc)
    return success_response(message='登录手机号更换成功', data=user_profile(user))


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
        return account_error_response(request, exc)
    return success_response(message='密码修改成功，请用新密码重新登录')


@router.post('/logout', summary='退出登录')
async def logout(current_user=Depends(get_current_user), db: AsyncSession = Depends(get_db)):
    is_logout = await clear_user_token(db, current_user.id)
    if not is_logout:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    await db.commit()
    return success_response(message='退出登录成功')


@router.get('/deleteUser', summary='预览注销影响')
async def preview_delete_user(
    request: Request,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> JSONResponse:
    user_id = current_user.id
    try:
        data = await preview_account_closure(db, user_id, current_user.token_version)
    except AccountNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except AccountSessionExpiredError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED) from exc
    except AccountClosureFailedError as exc:
        return internal_error_response(
            request, exc, data={'reason_code': 'ACCOUNT_CLOSURE_INTERNAL_ERROR'},
            operation={'user_id': user_id},
        )
    return api_response(200, '已核对注销影响', data, headers={'Cache-Control': 'no-store'})


@router.delete('/deleteUser', summary='注销用户')
async def delete_user(
    request: Request,
    current_user: Annotated[User, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    payload: AccountClosureRequest | None = None,
) -> JSONResponse:
    user_id = current_user.id
    try:
        data = await close_account(db, user_id, current_user.token_version,
                                   payload.confirmation_token if payload else None)
    except AccountNotFoundError as exc:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail=str(exc)) from exc
    except AccountSessionExpiredError as exc:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED) from exc
    except AccountClosureConflictError as exc:
        return api_response(409, str(exc), exc.data, headers={'Cache-Control': 'no-store'})
    except AccountClosureFailedError as exc:
        return internal_error_response(
            request, exc, data={'reason_code': 'ACCOUNT_CLOSURE_INTERNAL_ERROR'},
            operation={'user_id': user_id},
        )
    return success_response(message='注销成功', data=data)
