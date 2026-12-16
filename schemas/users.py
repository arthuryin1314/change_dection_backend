import re
from typing import Annotated

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, field_validator, model_validator

_MOBILE_RE = re.compile(r"^1[3-9]\d{9}$")


def _validate_password_mixed(value: str) -> str:
    if not (re.search(r"[A-Za-z]", value) and re.search(r"[0-9]", value)):
        raise ValueError("密码必须同时包含字母和数字")
    return value


NewPassword = Annotated[str, Field(min_length=6, max_length=20), AfterValidator(_validate_password_mixed)]
ExistingPassword = Annotated[str, Field(min_length=1, max_length=128)]


def _strip_required(value, field_name: str) -> str:
    if not isinstance(value, str):
        raise ValueError(f"{field_name}不能为空")
    result = value.strip()
    if not result:
        raise ValueError(f"{field_name}不能为空")
    return result


def _required_no_strip(value, field_name: str) -> str:
    if not isinstance(value, str) or value == "":
        raise ValueError(f"{field_name}不能为空")
    return value


class SmsPhoneRequest(BaseModel):
    telNum: str = Field(description="电话号码")

    @field_validator("telNum", mode="before")
    @classmethod
    def validate_tel_num(cls, value) -> str:
        return _strip_required(value, "电话号码")


class UserRequest(SmsPhoneRequest):
    name: str = Field(min_length=1, max_length=50, description="用户名")
    password: NewPassword = Field(description="密码")
    is_admin: bool = Field(default=False, strict=True, description="注册为管理员")
    request_id: str = Field(description="短信请求标识")
    code: str = Field(description="短信验证码")

    @field_validator("name", mode="before")
    @classmethod
    def validate_name(cls, value) -> str:
        return _strip_required(value, "用户名")


class UserLoginRequest(BaseModel):
    telNum: str = Field(..., min_length=11, max_length=11, description="电话号码")
    password: ExistingPassword = Field(description="密码")

    @field_validator("telNum", mode="before")
    @classmethod
    def validate_tel_num(cls, value) -> str:
        value = _strip_required(value, "电话号码")
        if not _MOBILE_RE.fullmatch(value):
            raise ValueError("手机号格式不正确")
        return value

    @field_validator("password", mode="before")
    @classmethod
    def validate_password(cls, value) -> str:
        return _required_no_strip(value, "密码")


class UserUpdateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    username: str = Field(..., min_length=1, max_length=50, description="用户名")

    @field_validator("username", mode="before")
    @classmethod
    def validate_name(cls, value) -> str:
        return _strip_required(value, "用户名")


class ChangePhoneRequest(SmsPhoneRequest):
    model_config = ConfigDict(extra="forbid")

    oldPassword: ExistingPassword = Field(description="当前密码")
    request_id: str = Field(description="短信请求标识")
    code: str = Field(description="短信验证码")

    @field_validator("oldPassword", mode="before")
    @classmethod
    def validate_old_password(cls, value) -> str:
        return _required_no_strip(value, "当前密码")


class PasswordResetVerifyRequest(SmsPhoneRequest):
    request_id: str = Field(description="短信请求标识")
    code: str = Field(description="短信验证码")


class PasswordResetRequest(SmsPhoneRequest):
    reset_token: str | None = Field(default=None, description="重置授权")
    password: NewPassword = Field(description="新密码")


class UserUpdatePassword(BaseModel):
    oldPassword: ExistingPassword = Field(description="旧密码")
    password: NewPassword = Field(description="新密码")

    @field_validator("oldPassword", mode="before")
    @classmethod
    def validate_old_password(cls, value) -> str:
        return _required_no_strip(value, "旧密码")

    @model_validator(mode="after")
    def check_new_password(self):
        if self.oldPassword == self.password:
            raise ValueError("新密码不能与旧密码相同")
        return self
