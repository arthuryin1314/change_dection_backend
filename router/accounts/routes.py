from dataclasses import replace
from datetime import datetime, timezone
import logging
from math import ceil
import re
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException, Path, Request
from fastapi.responses import JSONResponse
from passlib.exc import PasswordValueError
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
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
    create_token,
    create_user,
    get_user_by_telNum,
    list_user_accounts,
    promote_user,
    update_user_info as crud_update_user_info,
)
from models.sms_verification import PasswordResetAuthorization
from models.users import User
from services.accounts.account_closure import (
    AccountClosureBlockedError,
    AccountClosureFailedError,
    AccountNotFoundError,
    close_account,
)
from services.accounts.password_reset import AUTHORIZATION_SECONDS, issue_password_reset_authorization, reset_token_digest
from services.sms.verification import (
    SmsContext,
    SmsFailure,
    SmsPurpose,
    SmsVerificationError,
    SmsVerificationService,
    source_from_request,
)
from utils.security.get_user_by_token import get_current_user
from utils.web.response import api_response, success_response
from utils.security.passwords import get_password_hash, verify_password

router = APIRouter(prefix='/api/users', tags=['users'])
logger = logging.getLogger(__name__)

_SMS_ERRORS = {
    SmsFailure.WAIT: (429, '请等待倒计时结束后重试'),
    SmsFailure.INCORRECT_CODE: (400, '短信验证码不正确'),
    SmsFailure.REAPPLY: (400, '请重新获取短信验证码'),
    SmsFailure.UNAVAILABLE: (503, '短信验证暂时不可用，请稍后重试'),
}


def _retry_after(retry_at: datetime) -> int:
    return max(0, ceil((retry_at - datetime.now(timezone.utc)).total_seconds()))


def _sms_context(purpose: SmsPurpose, phone: str, user: User | None = None) -> SmsContext:
    try:
        if user is None:
            return SmsContext(purpose, phone)
        return SmsContext(purpose, phone, user.id, user.phone_binding_version)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=f'telNum: {exc}') from None


def _sms_error_response(exc: SmsVerificationError) -> JSONResponse:
    code, message = _SMS_ERRORS[exc.reason]
    data: dict[str, str | int] = {'error_code': exc.reason.value}
    if exc.retry_at is not None:
        data['retry_after'] = _retry_after(exc.retry_at)
    return api_response(code, message, data)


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
    context = _sms_context(SmsPurpose.REGISTRATION, user_data.telNum)
    async with db.begin():
        if await get_user_by_telNum(db, context.phone) is not None:
            raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='手机号已被注册')

    return await _send_sms(request, context)


async def _password_reset_context(db: AsyncSession, phone: str) -> SmsContext:
    context = _sms_context(SmsPurpose.PASSWORD_RESET, phone)
    user = await get_user_by_telNum(db, phone)
    if user is not None and user.phone_verified_at is not None:
        return replace(context, account_id=user.id, binding_version=user.phone_binding_version)
    return context


@router.post('/resetPassword/sms', summary='请求找回密码短信验证码')
async def send_password_reset_sms(
    user_data: SmsPhoneRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> JSONResponse:
    async with db.begin():
        context = await _password_reset_context(db, user_data.telNum)
    return await _send_sms(request, context, message='短信请求已受理')


@router.post('/resetPassword/verify', summary='核验找回密码短信验证码')
async def verify_password_reset_sms(
    user_data: PasswordResetVerifyRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> JSONResponse:
    async with db.begin():
        context = await _password_reset_context(db, user_data.telNum)
    service: SmsVerificationService = request.app.state.sms_verification
    try:
        result = await service.verify(context, user_data.request_id, user_data.code)
        token = await issue_password_reset_authorization(db, service, context, user_data.request_id, result)
    except SmsVerificationError as exc:
        return _sms_error_response(exc)
    except SQLAlchemyError as exc:
        # The SMS proof commits independently and cannot be reused after a failed issuance.
        logger.error('重置授权签发失败，异常类型 %s', type(exc).__name__)
        return api_response(500, '验证失败，请重新获取短信验证码', {'error_code': SmsFailure.REAPPLY.value})

    response = success_response(message='身份验证成功', data={
        'reset_token': token,
        'expires_in': AUTHORIZATION_SECONDS,
    })
    response.headers['Cache-Control'] = 'no-store'
    return response


@router.put('/resetPassword', summary='重置登录密码')
async def reset_password(
    user_data: PasswordResetRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> JSONResponse:
    context = _sms_context(SmsPurpose.PASSWORD_RESET, user_data.telNum)
    token = user_data.reset_token
    if token is None or not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
        return _sms_error_response(SmsVerificationError(SmsFailure.REAPPLY))

    digest = reset_token_digest(token)
    service: SmsVerificationService = request.app.state.sms_verification
    try:
        async with db.begin():
            account_id = await db.scalar(select(PasswordResetAuthorization.account_id).where(
                PasswordResetAuthorization.token_digest == digest,
            ))
            if account_id is None:
                raise SmsVerificationError(SmsFailure.REAPPLY)

            # Take the same account lock as change-phone, then reread the grant after any competing write.
            user = await db.get(User, account_id, with_for_update=True)
            authorization = await db.get(PasswordResetAuthorization, digest)
            if (
                user is None or authorization is None or user.phone_verified_at is None
                or user.phone != context.phone or user.phone_binding_version != authorization.binding_version
            ):
                raise SmsVerificationError(SmsFailure.REAPPLY)
            binding = replace(context, account_id=user.id, binding_version=user.phone_binding_version)
            await service.lock_consumed_request(db, binding, authorization.request_id)
            database_now = (await db.execute(select(func.clock_timestamp()))).scalar_one()
            if authorization.expires_at <= database_now:
                raise SmsVerificationError(SmsFailure.REAPPLY)

            try:
                matches_current = verify_password(user_data.password, user.password)
            except PasswordValueError:
                # Old bcrypt records cannot match every input that bcrypt_sha256 accepts.
                matches_current = False
            if matches_current:
                return api_response(400, '新密码不能与旧密码相同', None)

            user.password = get_password_hash(user_data.password)
            await clear_user_token(db, user.id)
            await db.execute(delete(PasswordResetAuthorization).where(
                PasswordResetAuthorization.account_id == user.id,
            ))
    except SmsVerificationError as exc:
        return _sms_error_response(exc)
    except SQLAlchemyError as exc:
        logger.error('重置密码事务失败，异常类型 %s', type(exc).__name__)
        return api_response(500, '密码保存失败，请稍后重试', None)

    return success_response(message='密码重置成功，请重新登录')


async def _send_sms(request: Request, context: SmsContext, *, message: str = '短信验证码已发送') -> JSONResponse:
    try:
        source = source_from_request(request)
    except ValueError:
        return _sms_error_response(SmsVerificationError(SmsFailure.UNAVAILABLE))

    service: SmsVerificationService = request.app.state.sms_verification
    try:
        receipt = await service.send(context, source=source)
    except SmsVerificationError as exc:
        return _sms_error_response(exc)

    return success_response(message=message, data={
        'request_id': receipt.request_id,
        'masked_phone': receipt.masked_phone,
        'sign': receipt.sign,
        'retry_after': _retry_after(receipt.retry_at),
    })


@router.post('/register', summary='注册用户')
async def register_user(
    user_data: UserRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
) -> JSONResponse:
    context = _sms_context(SmsPurpose.REGISTRATION, user_data.telNum)
    service: SmsVerificationService = request.app.state.sms_verification
    try:
        result = await service.verify(context, user_data.request_id, user_data.code)
        await service.consume(context, user_data.request_id, result)
    except SmsVerificationError as exc:
        return _sms_error_response(exc)

    try:
        async with db.begin():
            user = await create_user(db, user_data, phone_verified_at=datetime.now(timezone.utc))
            token = await create_token(db, user.id)
    except Exception as exc:
        # The SMS result has already been consumed in a separate transaction.
        data = {'error_code': SmsFailure.REAPPLY.value}
        if isinstance(exc, IntegrityError) and getattr(exc.orig, 'sqlstate', None) == '23505':
            return api_response(409, '用户名或手机号已被注册，请重新获取短信验证码', data)
        logger.error('注册事务失败，异常类型 %s', type(exc).__name__)
        return api_response(500, '注册失败，请重新获取短信验证码', data)

    return success_response(message='注册成功', data={
        'token': token,
        'userInfo': _user_profile(user),
    })


@router.post('/login', summary='用户登录')
async def login_user(form_data: UserLoginRequest, db: AsyncSession = Depends(get_db)):
    # 逻辑:查找用户存不存在,如果存在,验证密码是否正确,如果正确,生成token返回
    db_user = await get_user_by_telNum(db, form_data.telNum)
    if not db_user:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="用户不存在")
    if not verify_password(form_data.password, db_user.password):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="密码错误")
    token = await create_token(db, db_user.id)
    await db.commit()
    return success_response(message='登录成功', data={
        'token': token,
        'userInfo': _user_profile(db_user),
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
    context = _sms_context(SmsPurpose.CHANGE_PHONE, user_data.telNum, current_user)
    if await get_user_by_telNum(db, context.phone) is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='手机号已被占用')

    await db.rollback()
    return await _send_sms(request, context)


@router.put('/changePhone', summary='更换登录手机号')
async def change_phone(
    user_data: ChangePhoneRequest,
    request: Request,
    db: Annotated[AsyncSession, Depends(get_db)],
    current_user: Annotated[User, Depends(get_current_user)],
) -> JSONResponse:
    context = _sms_context(SmsPurpose.CHANGE_PHONE, user_data.telNum, current_user)
    user_id, token_version, password_hash = current_user.id, current_user.token_version, current_user.password
    try:
        password_matches = verify_password(user_data.oldPassword, password_hash)
    except PasswordValueError:
        password_matches = False
    if not password_matches:
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail='当前密码错误')
    if await get_user_by_telNum(db, context.phone) is not None:
        raise HTTPException(status_code=status.HTTP_409_CONFLICT, detail='手机号已被占用')

    # Release the authentication read transaction before calling PNVS.
    await db.rollback()
    service: SmsVerificationService = request.app.state.sms_verification
    try:
        result = await service.verify(context, user_data.request_id, user_data.code)
        # The account may have changed while PNVS was verifying the code.
        async with db.begin():
            latest = (await db.execute(
                select(User.token_version, User.phone_binding_version).where(User.id == user_id)
            )).one_or_none()
        if latest is None or latest.token_version != token_version:
            raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='token过期或无效')
        if latest.phone_binding_version != context.binding_version:
            raise SmsVerificationError(SmsFailure.REAPPLY)
        await service.consume(context, user_data.request_id, result)
    except SmsVerificationError as exc:
        return _sms_error_response(exc)

    retry = {'error_code': SmsFailure.REAPPLY.value}
    try:
        async with db.begin():
            user = await db.get(User, user_id, populate_existing=True, with_for_update=True)
            if user is None or user.token_version != token_version:
                raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='token过期或无效')
            if user.password != password_hash or user.phone_binding_version != context.binding_version:
                return _sms_error_response(SmsVerificationError(SmsFailure.REAPPLY))
            if await get_user_by_telNum(db, context.phone) is not None:
                return api_response(409, '手机号已被占用，请重新获取短信验证码', retry)
            changed = await db.execute(
                update(User).where(User.id == user_id)
                .values(phone=context.phone, phone_verified_at=datetime.now(timezone.utc))
                .returning(User).execution_options(populate_existing=True)
            )
            user = changed.scalar_one()
    except SQLAlchemyError as exc:
        # The SMS result was consumed before this transaction and must be obtained again after rollback.
        if isinstance(exc, IntegrityError) and getattr(exc.orig, 'sqlstate', None) == '23505':
            return api_response(409, '手机号已被占用，请重新获取短信验证码', retry)
        logger.error('换号事务失败，异常类型 %s', type(exc).__name__)
        return api_response(500, '换号失败，请重新获取短信验证码', retry)

    return success_response(message='登录手机号更换成功', data=_user_profile(user))


@router.put('/updatePassword', summary='更新用户密码')
async def update_password(
        pass_form: UserUpdatePassword,
        db: AsyncSession = Depends(get_db),
        current_user=Depends(get_current_user)
):
    user_id, token_version = current_user.id, current_user.token_version
    # Refresh the authenticated ORM object after any preceding password write releases the account lock.
    user = await db.get(User, user_id, populate_existing=True, with_for_update=True)
    if user is None:
        raise HTTPException(status_code=status.HTTP_404_NOT_FOUND, detail="用户不存在")
    if user.token_version != token_version:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail='token过期或无效')

    if not verify_password(pass_form.oldPassword, user.password):
        raise HTTPException(status_code=status.HTTP_400_BAD_REQUEST, detail="旧密码错误")
    user.password = get_password_hash(pass_form.password)
    await clear_user_token(db, user_id)
    await db.commit()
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
