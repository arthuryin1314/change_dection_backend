from dataclasses import replace
from datetime import timedelta
from hashlib import sha256
from ipaddress import IPv4Address, IPv6Address
import logging
import re
from secrets import token_urlsafe

from passlib.exc import PasswordValueError
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts import password_reset as reset_records, users
from schemas.accounts.users import PasswordResetRequest, PasswordResetVerifyRequest
from services.accounts.errors import AccountError, AccountFailure
from services.accounts.sms import send_sms, sms_context
from services.sms.verification import (
    SmsContext,
    SmsFailure,
    SmsPurpose,
    SmsReceipt,
    SmsVerificationError,
    SmsVerificationService,
)
from utils.security.passwords import get_password_hash, verify_password


AUTHORIZATION_SECONDS = 300
logger = logging.getLogger(__name__)


def reset_token_digest(token: str) -> str:
    return sha256(token.encode()).hexdigest()


async def _password_reset_context(db: AsyncSession, phone: str) -> SmsContext:
    context = sms_context(SmsPurpose.PASSWORD_RESET, phone)
    async with db.begin():
        user = await users.get_user_by_telNum(db, phone)
        if user is not None and user.phone_verified_at is not None:
            return replace(context, account_id=user.id, binding_version=user.phone_binding_version)
    return context


async def send_password_reset_sms(
    db: AsyncSession, sms: SmsVerificationService, phone: str, source: IPv4Address | IPv6Address | None,
) -> SmsReceipt:
    context = await _password_reset_context(db, phone)
    return await send_sms(sms, context, source)


async def verify_password_reset_sms(
    db: AsyncSession, sms: SmsVerificationService, request: PasswordResetVerifyRequest,
) -> str:
    context = await _password_reset_context(db, request.telNum)
    try:
        proof = await sms.verify(context, request.request_id, request.code)
        return await issue_password_reset_authorization(db, sms, context, request.request_id, proof)
    except SQLAlchemyError as exc:
        # The SMS proof commits independently and cannot be reused after a failed issuance.
        logger.error('重置授权签发失败，异常类型 %s', type(exc).__name__)
        raise AccountError(AccountFailure.RESET_AUTHORIZATION_FAILED) from exc


async def issue_password_reset_authorization(
    db: AsyncSession, sms: SmsVerificationService, context: SmsContext, request_id: str, proof: str,
) -> str:
    if context.purpose != SmsPurpose.PASSWORD_RESET:
        raise SmsVerificationError(SmsFailure.REAPPLY)
    async with db.begin():
        if await users.get_verified_binding(db, context.account_id, context.phone, context.binding_version) is None:
            raise SmsVerificationError(SmsFailure.REAPPLY)

    # Commit consumption before starting the independent authorization write.
    await sms.consume(context, request_id, proof)
    async with db.begin():
        user = await users.get_verified_binding(db, context.account_id, context.phone, context.binding_version, lock=True)
        if user is None:
            raise SmsVerificationError(SmsFailure.REAPPLY)
        await sms.lock_consumed_request(db, context, request_id)
        token = token_urlsafe(32)
        await reset_records.delete_authorizations(db, user.id)
        await reset_records.create_authorization(
            db, reset_token_digest(token), user.id, user.phone_binding_version,
            request_id, timedelta(seconds=AUTHORIZATION_SECONDS),
        )
    return token


async def reset_password(db: AsyncSession, sms: SmsVerificationService, request: PasswordResetRequest) -> bool:
    context = sms_context(SmsPurpose.PASSWORD_RESET, request.telNum)
    token = request.reset_token
    if token is None or not re.fullmatch(r'[A-Za-z0-9_-]{43}', token):
        raise SmsVerificationError(SmsFailure.REAPPLY)

    digest = reset_token_digest(token)
    try:
        async with db.begin():
            account_id = await reset_records.authorization_account_id(db, digest)
            if account_id is None:
                raise SmsVerificationError(SmsFailure.REAPPLY)

            # Use the same account lock as phone change, then reread the grant after any competing write.
            user = await users.get_user_by_id(db, account_id, lock=True)
            authorization = await reset_records.get_authorization(db, digest)
            if (
                user is None or authorization is None or user.phone_verified_at is None
                or user.phone != context.phone or user.phone_binding_version != authorization.binding_version
            ):
                raise SmsVerificationError(SmsFailure.REAPPLY)
            binding = replace(context, account_id=user.id, binding_version=user.phone_binding_version)
            await sms.lock_consumed_request(db, binding, authorization.request_id)
            if authorization.expires_at <= await reset_records.database_time(db):
                raise SmsVerificationError(SmsFailure.REAPPLY)

            try:
                matches_current = verify_password(request.password, user.password)
            except PasswordValueError:
                # Old bcrypt records cannot match every input that bcrypt_sha256 accepts.
                matches_current = False
            if matches_current:
                return False

            await users.update_password_and_revoke_sessions(db, user, get_password_hash(request.password))
            await reset_records.delete_authorizations(db, user.id)
    except SQLAlchemyError as exc:
        logger.error('重置密码事务失败，异常类型 %s', type(exc).__name__)
        raise AccountError(AccountFailure.PASSWORD_RESET_FAILED) from exc
    return True
