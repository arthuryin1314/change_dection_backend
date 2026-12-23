import logging
import re
from uuid import uuid4

from fastapi import Request
from fastapi.exceptions import RequestValidationError
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from starlette import status
from starlette.exceptions import HTTPException

from utils.web.errors import INTERNAL_ERROR_MESSAGE
from utils.web.response import error_response

logger = logging.getLogger(__name__)
_CHINESE = re.compile(r"[\u3400-\u9fff]")
_VALIDATION_MESSAGES = {
    "missing": "请填写必填项",
    "json_invalid": "提交内容格式不正确，请检查后重试",
    "int_parsing": "请填写整数",
    "int_type": "请填写整数",
    "float_parsing": "请填写有效数字",
    "float_type": "请填写有效数字",
    "finite_number": "请填写有限的数字",
    "string_type": "请填写文本",
    "string_pattern_mismatch": "填写格式不正确，请按要求修改",
    "date_from_datetime_parsing": "请填写有效日期",
    "date_parsing": "请填写有效日期",
    "uuid_parsing": "编号格式不正确，请检查后重试",
    "literal_error": "请选择支持的选项",
    "enum": "请选择支持的选项",
    "list_type": "请填写列表",
    "bool_type": "请选择是或否",
    "bool_parsing": "请选择是或否",
    "extra_forbidden": "此项不能在这里修改",
}
_VALIDATION_LIMITS = {
    "string_too_short": ("min_length", "请至少填写 {} 个字符"),
    "string_too_long": ("max_length", "请填写不超过 {} 个字符"),
    "too_short": ("min_length", "请至少选择 {} 项"),
    "too_long": ("max_length", "请选择不超过 {} 项"),
    "greater_than": ("gt", "请填写大于 {} 的数字"),
    "greater_than_equal": ("ge", "请填写大于或等于 {} 的数字"),
    "less_than": ("lt", "请填写小于 {} 的数字"),
    "less_than_equal": ("le", "请填写小于或等于 {} 的数字"),
}
_HTTP_ERRORS = {
    400: ("INVALID_REQUEST", "提交内容格式不正确，请检查后重试"),
    401: ("AUTH_REQUIRED", "请重新登录后继续操作"),
    403: ("PERMISSION_DENIED", "当前账号无权执行此操作"),
    404: ("NOT_FOUND", "找不到所需内容，请核对后重试"),
    405: ("METHOD_NOT_ALLOWED", "当前入口不支持此操作，请返回原页面重试"),
    409: ("CONFLICT", "当前状态无法执行此操作，请刷新后再试"),
    413: ("UPLOAD_TOO_LARGE", "上传文件太大，请检查大小后重新选择"),
    422: ("INVALID_FIELD", "请检查提交内容后重试"),
    429: ("RATE_LIMITED", "操作过于频繁，请稍后重试"),
}


def validation_issue(errors) -> tuple[str, str | None]:
    if not errors:
        return "请检查提交内容后重试", None
    first = errors[0]
    ctx = first.get("ctx") or {}
    loc = first.get("loc", ())
    if loc and loc[0] in {"body", "query", "path", "header", "cookie"}:
        loc = loc[1:]
    error_type = first["type"]
    field = ".".join(map(str, loc)) if loc and error_type != "json_invalid" else None
    if error_type in _VALIDATION_LIMITS:
        limit, message = _VALIDATION_LIMITS[error_type]
        return message.format(ctx[limit]), field
    if error_type in {"value_error", "assertion_error"}:
        message = str(ctx.get("error_message") or ctx.get("error") or "")
        if _CHINESE.search(message):
            return message, field
    return _VALIDATION_MESSAGES.get(error_type, "填写格式不正确，请按要求修改"), field


def _get_orig_sqlstate(orig) -> str | None:
    sqlstate = getattr(orig, "sqlstate", None)
    if sqlstate:
        return str(sqlstate)

    pgcode = getattr(orig, "pgcode", None)
    if pgcode:
        return str(pgcode)

    return None


def _get_orig_constraint_name(orig) -> str | None:
    # asyncpg style
    constraint_name = getattr(orig, "constraint_name", None)
    if constraint_name:
        return str(constraint_name)
    # SQLAlchemy's asyncpg adapter copies SQLSTATE but wraps the actual violation.
    cause_constraint = getattr(orig.__cause__, "constraint_name", None) if isinstance(orig, BaseException) else None
    if cause_constraint:
        return str(cause_constraint)

    # psycopg2 style
    diag = getattr(orig, "diag", None)
    diag_constraint = getattr(diag, "constraint_name", None) if diag else None
    if diag_constraint:
        return str(diag_constraint)

    return None


async def request_validation_exception_handler(request: Request, exc: RequestValidationError):
    message, field = validation_issue(exc.errors())
    data = {"error_code": "INVALID_FIELD"}
    if field is not None:
        data["field"] = field
    return error_response(422, message, data)


async def http_exception_handler(request: Request, exc: HTTPException):
    if exc.status_code >= 500:
        data = exc.detail.get("data") if isinstance(exc.detail, dict) else None
        return internal_error_response(request, exc, code=exc.status_code, data=data)
    error_code, message = _HTTP_ERRORS.get(exc.status_code, ("REQUEST_REJECTED", "当前无法执行此操作"))
    data = {"error_code": error_code}
    if exc.status_code != 401:
        if isinstance(exc.detail, dict):
            data.update(exc.detail.get("data", {}))
            detail = exc.detail.get("message")
        else:
            detail = exc.detail
        if isinstance(detail, str) and _CHINESE.search(detail):
            message = detail
    return error_response(exc.status_code, message, data, headers=exc.headers)


def internal_error_response(
    request: Request, exc: Exception, *, code: int = 500, data: dict | None = None, operation: dict | None = None,
):
    trace_id = uuid4().hex
    logger.error(
        "服务器异常 trace_id=%s method=%s path=%s operation=%s",
        trace_id, request.method, request.url.path, {**request.path_params, **(operation or {})},
        exc_info=exc,
    )
    return error_response(code, INTERNAL_ERROR_MESSAGE, {
        "error_code": "INTERNAL_ERROR", **(data or {}), "trace_id": trace_id,
    })


async def integrity_error_handler(request: Request, exc: IntegrityError):
    orig = exc.orig
    error_msg = str(orig)
    sqlstate = _get_orig_sqlstate(orig)
    constraint_name = (_get_orig_constraint_name(orig) or "").lower()

    detail = "数据约束冲突，请检查输入"
    status_code = status.HTTP_400_BAD_REQUEST

    # PostgreSQL unique_violation
    if sqlstate == "23505":
        status_code = status.HTTP_409_CONFLICT
        if "username" in constraint_name:
            detail = "用户名已存在"
        elif "phone" in constraint_name:
            detail = "手机号已存在"
        else:
            detail = "用户名或手机号已被注册"
    # PostgreSQL foreign_key_violation
    elif sqlstate == "23503":
        detail = "关联数据不存在"
    else:
        # Fallback for non-PostgreSQL drivers/messages.
        lower_msg = error_msg.lower()
        if "duplicate entry" in lower_msg or "unique" in lower_msg:
            status_code = status.HTTP_409_CONFLICT
            detail = "用户名或手机号已被注册"
        elif "foreign key" in lower_msg:
            detail = "关联数据不存在"

    data = {"error_code": "DATA_CONFLICT"}
    if "username" in constraint_name:
        data["field"] = "username"
    elif "phone" in constraint_name:
        data["field"] = "telNum"
    return error_response(status_code, detail, data)


async def sqlalchemy_error_handler(request: Request, exc: SQLAlchemyError):
    return internal_error_response(request, exc)


async def general_exception_handler(request: Request, exc: Exception):
    return internal_error_response(request, exc)
