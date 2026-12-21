from datetime import datetime, timezone
from ipaddress import IPv4Address, IPv6Address
import logging

from passlib.exc import PasswordValueError
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts import users
from models.users import User
from schemas.accounts.users import ChangePhoneRequest
from services.accounts.errors import AccountError, AccountFailure
from services.accounts.sms import send_sms, sms_context
from services.sms.verification import SmsFailure, SmsPurpose, SmsReceipt, SmsVerificationError, SmsVerificationService
from utils.security.passwords import verify_password


logger = logging.getLogger(__name__)


async def send_change_phone_sms(
    db: AsyncSession, sms: SmsVerificationService, phone: str, current_user: User,
    source: IPv4Address | IPv6Address | None,
) -> SmsReceipt:
    context = sms_context(SmsPurpose.CHANGE_PHONE, phone, current_user)
    if await users.get_user_by_telNum(db, context.phone) is not None:
        raise AccountError(AccountFailure.PHONE_OCCUPIED)
    await db.rollback()
    return await send_sms(sms, context, source)


async def change_phone(
    db: AsyncSession, sms: SmsVerificationService, request: ChangePhoneRequest, current_user: User,
) -> User:
    context = sms_context(SmsPurpose.CHANGE_PHONE, request.telNum, current_user)
    user_id, token_version, password_hash = current_user.id, current_user.token_version, current_user.password
    try:
        password_matches = verify_password(request.oldPassword, password_hash)
    except PasswordValueError:
        password_matches = False
    if not password_matches:
        raise AccountError(AccountFailure.CURRENT_PASSWORD_INCORRECT)
    if await users.get_user_by_telNum(db, context.phone) is not None:
        raise AccountError(AccountFailure.PHONE_OCCUPIED)

    # Release the authentication read transaction before waiting for the SMS provider.
    await db.rollback()
    proof = await sms.verify(context, request.request_id, request.code)
    async with db.begin():
        versions = await users.get_user_versions(db, user_id)
    if versions is None:
        raise AccountError(AccountFailure.SESSION_CHANGED)
    latest_token_version, latest_binding_version = versions
    if latest_token_version != token_version:
        raise AccountError(AccountFailure.SESSION_CHANGED)
    if latest_binding_version != context.binding_version:
        raise SmsVerificationError(SmsFailure.REAPPLY)
    await sms.consume(context, request.request_id, proof)

    try:
        async with db.begin():
            user = await users.get_user_by_id(db, user_id, lock=True, refresh=True)
            if user is None or user.token_version != token_version:
                raise AccountError(AccountFailure.SESSION_CHANGED)
            if user.password != password_hash or user.phone_binding_version != context.binding_version:
                raise SmsVerificationError(SmsFailure.REAPPLY)
            if await users.get_user_by_telNum(db, context.phone) is not None:
                raise AccountError(AccountFailure.PHONE_CHANGE_CONFLICT)
            user = await users.update_phone(db, user_id, context.phone, datetime.now(timezone.utc))
    except SQLAlchemyError as exc:
        # Consumption is independent, so a failed account write requires a fresh code.
        if isinstance(exc, IntegrityError) and getattr(exc.orig, 'sqlstate', None) == '23505':
            raise AccountError(AccountFailure.PHONE_CHANGE_CONFLICT) from exc
        logger.error('换号事务失败，异常类型 %s', type(exc).__name__)
        raise AccountError(AccountFailure.PHONE_CHANGE_FAILED) from exc
    return user
