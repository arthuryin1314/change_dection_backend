from datetime import datetime, timezone
from ipaddress import IPv4Address, IPv6Address
import logging

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts import users
from models.users import User
from schemas.accounts.users import UserRequest
from services.accounts.credentials import issue_session_token
from services.accounts.errors import AccountError, AccountFailure
from services.accounts.sms import send_sms, sms_context
from services.sms.verification import SmsPurpose, SmsReceipt, SmsVerificationService
from utils.security.passwords import get_password_hash


logger = logging.getLogger(__name__)


async def send_registration_sms(
    db: AsyncSession, sms: SmsVerificationService, phone: str, source: IPv4Address | IPv6Address | None,
) -> SmsReceipt:
    context = sms_context(SmsPurpose.REGISTRATION, phone)
    async with db.begin():
        if await users.get_user_by_telNum(db, context.phone) is not None:
            raise AccountError(AccountFailure.PHONE_REGISTERED)
    return await send_sms(sms, context, source)


async def register_account(
    db: AsyncSession, sms: SmsVerificationService, request: UserRequest,
) -> tuple[User, str]:
    context = sms_context(SmsPurpose.REGISTRATION, request.telNum)
    proof = await sms.verify(context, request.request_id, request.code)
    await sms.consume(context, request.request_id, proof)

    try:
        async with db.begin():
            user = await users.create_user(
                db, request.name, get_password_hash(request.password), context.phone, request.is_admin,
                phone_verified_at=datetime.now(timezone.utc),
            )
            token = issue_session_token(user)
    except Exception as exc:
        # The SMS result has already been consumed in a separate transaction.
        if isinstance(exc, IntegrityError) and getattr(exc.orig, 'sqlstate', None) == '23505':
            raise AccountError(AccountFailure.REGISTRATION_CONFLICT) from exc
        logger.error('注册事务失败，异常类型 %s', type(exc).__name__)
        raise AccountError(AccountFailure.REGISTRATION_FAILED) from exc
    return user, token
