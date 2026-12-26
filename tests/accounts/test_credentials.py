import asyncio
from datetime import datetime, timezone
from ipaddress import ip_address
from threading import Event
from unittest.mock import AsyncMock

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts import password_reset as reset_records, users
from models.sms_verification import PasswordResetAuthorization
from models.users import User
from schemas.accounts.users import ChangePhoneRequest, PasswordResetRequest, UserLoginRequest, UserUpdatePassword
from services.accounts.credentials import change_password, login
from services.accounts.errors import AccountError, AccountFailure
from services.accounts.password_reset import reset_password
from services.accounts.phone_change import change_phone
from services.accounts.registration import send_registration_sms
from services.sms.verification import SmsFailure, SmsVerificationError, SmsVerificationService
from utils.security.passwords import get_password_hash, pwd_context, verify_password


def test_login_allows_other_async_work_while_password_verification_is_running(monkeypatch):
    password = "current9"
    user = User(id=7, password=get_password_hash(password), phone_binding_version=1, token_version=0)
    db = AsyncMock(spec=AsyncSession)
    monkeypatch.setattr(users, "get_user_by_telNum", AsyncMock(return_value=user))
    monkeypatch.setattr(users, "get_user_by_id", AsyncMock(return_value=user))
    original_verify = pwd_context.verify

    async def login_while_running_other_work():
        loop = asyncio.get_running_loop()
        verifying = asyncio.Event()
        resume = Event()

        def pause_verification(plain_password, password_hash):
            loop.call_soon_threadsafe(verifying.set)
            assert resume.wait(2), "Password verification blocked unrelated async work"
            return original_verify(plain_password, password_hash)

        monkeypatch.setattr(pwd_context, "verify", pause_verification)
        request = UserLoginRequest(telNum="13800138000", password=password)
        logging_in = asyncio.create_task(login(db, request))
        await verifying.wait()
        resume.set()
        return await logging_in

    logged_in, token = asyncio.run(login_while_running_other_work())
    assert logged_in.id == 7
    assert token


def test_change_password_rejects_a_session_superseded_by_another_password_change(monkeypatch):
    old_hash = get_password_hash("previous9")
    current_hash = get_password_hash("current9")
    authenticated = User(id=7, password=old_hash, token_version=0)
    stored = User(id=7, password=current_hash, token_version=1)
    db = AsyncMock(spec=AsyncSession)
    monkeypatch.setattr(users, "get_user_by_id", AsyncMock(return_value=stored))
    request = UserUpdatePassword(oldPassword="previous9", password="newpassword9")

    with pytest.raises(AccountError) as error:
        asyncio.run(change_password(db, request, authenticated))

    assert error.value.reason == AccountFailure.SESSION_CHANGED
    assert verify_password("current9", stored.password)


def test_registration_sms_rejects_a_phone_that_already_has_an_account(monkeypatch):
    phone = "13800138000"
    db = AsyncMock(spec=AsyncSession)
    monkeypatch.setattr(users, "get_user_by_telNum", AsyncMock(return_value=User(id=7, phone=phone)))
    sms = AsyncMock(spec=SmsVerificationService)

    with pytest.raises(AccountError) as error:
        asyncio.run(send_registration_sms(db, sms, phone, ip_address("192.0.2.1")))

    assert error.value.reason == AccountFailure.PHONE_REGISTERED


def test_change_phone_leaves_sms_proof_unconsumed_when_the_session_changes_during_verification(monkeypatch):
    authenticated = User(id=7, password=get_password_hash("previous9"), token_version=0, phone_binding_version=1)
    db = AsyncMock(spec=AsyncSession)
    monkeypatch.setattr(users, "get_user_by_telNum", AsyncMock(return_value=None))
    monkeypatch.setattr(users, "get_user_versions", AsyncMock(return_value=(1, 1)))
    sms = AsyncMock(spec=SmsVerificationService)
    sms.verify.return_value = "verified-proof"
    request = ChangePhoneRequest(
        telNum="13800138000", oldPassword="previous9", request_id="request-for-new-phone", code="123456",
    )

    with pytest.raises(AccountError) as error:
        asyncio.run(change_phone(db, sms, request, authenticated))

    assert error.value.reason == AccountFailure.SESSION_CHANGED
    sms.consume.assert_not_awaited()


def test_reset_password_rejects_authorization_from_an_earlier_binding_of_the_same_phone(monkeypatch):
    phone = "13800138000"
    db = AsyncMock(spec=AsyncSession)
    stored = User(
        id=7, phone=phone, phone_binding_version=3, phone_verified_at=datetime.now(timezone.utc),
    )
    monkeypatch.setattr(reset_records, "authorization_account_id", AsyncMock(return_value=7))
    monkeypatch.setattr(users, "get_user_by_id", AsyncMock(return_value=stored))
    monkeypatch.setattr(reset_records, "get_authorization", AsyncMock(return_value=PasswordResetAuthorization(binding_version=1)))
    sms = AsyncMock(spec=SmsVerificationService)
    request = PasswordResetRequest(telNum=phone, password="newpassword9", reset_token="x" * 43)

    with pytest.raises(SmsVerificationError) as error:
        asyncio.run(reset_password(db, sms, request))

    assert error.value.reason == SmsFailure.REAPPLY
