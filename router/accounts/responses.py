from fastapi import HTTPException, Request
from fastapi.responses import JSONResponse

from models.users import User
from services.accounts.errors import AccountError, AccountFailure
from services.sms.verification import SmsFailure
from utils.web.exception import internal_error_response
from utils.web.response import api_response


_ACCOUNT_HTTP_ERRORS = {
    AccountFailure.ACCOUNT_NOT_FOUND: (404, '用户不存在'),
    AccountFailure.SESSION_CHANGED: (401, '请重新登录后继续操作'),
    AccountFailure.LOGIN_ACCOUNT_NOT_FOUND: (400, '该手机号尚未注册，请核对手机号或先注册'),
    AccountFailure.LOGIN_PASSWORD_INCORRECT: (400, '密码错误'),
    AccountFailure.OLD_PASSWORD_INCORRECT: (400, '原密码不正确'),
    AccountFailure.INVALID_PHONE: (422, '请输入正确的 11 位手机号'),
    AccountFailure.PHONE_REGISTERED: (409, '该手机号已注册，请直接登录或换用其他手机号'),
    AccountFailure.CURRENT_PASSWORD_INCORRECT: (400, '当前密码错误'),
    AccountFailure.PHONE_OCCUPIED: (409, '新手机号已被占用，请换一个手机号'),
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
    AccountFailure.REGISTRATION_CONFLICT: '用户名或手机号已被注册，请更换后再获取短信验证码',
    AccountFailure.PHONE_CHANGE_CONFLICT: '新手机号已被占用，请换一个手机号并重新获取短信验证码',
}
_ACCOUNT_INTERNAL_ERRORS = {
    AccountFailure.REGISTRATION_FAILED: {**_REAPPLY, 'reason_code': 'REGISTER_INTERNAL_ERROR'},
    AccountFailure.PHONE_CHANGE_FAILED: {**_REAPPLY, 'reason_code': 'PHONE_CHANGE_INTERNAL_ERROR'},
    AccountFailure.RESET_AUTHORIZATION_FAILED: {**_REAPPLY, 'reason_code': 'PASSWORD_RESET_VERIFICATION_INTERNAL_ERROR'},
    AccountFailure.PASSWORD_RESET_FAILED: {'reason_code': 'PASSWORD_RESET_INTERNAL_ERROR'},
}


def account_error_response(request: Request, exc: AccountError) -> JSONResponse:
    if exc.reason in _ACCOUNT_INTERNAL_ERRORS:
        return internal_error_response(request, exc, data=_ACCOUNT_INTERNAL_ERRORS[exc.reason])
    if exc.reason in _ACCOUNT_RESPONSE_ERRORS:
        return api_response(409, _ACCOUNT_RESPONSE_ERRORS[exc.reason], _REAPPLY)
    code, message = _ACCOUNT_HTTP_ERRORS[exc.reason]
    field = _ACCOUNT_ERROR_FIELDS.get(exc.reason)
    detail = {"message": message, "data": {"field": field}} if field is not None else message
    raise HTTPException(status_code=code, detail=detail) from exc


def user_profile(user: User) -> dict[str, int | str | bool]:
    return {
        'id': user.id,
        'username': user.username,
        'telNum': user.phone,
        'phone_verified': user.phone_verified_at is not None,
        'is_admin': user.is_admin,
    }
