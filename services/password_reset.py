from datetime import timedelta
from hashlib import sha256
from secrets import token_urlsafe

from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.sms_verification import PasswordResetAuthorization
from models.users import User
from services.sms_verification import SmsContext, SmsFailure, SmsPurpose, SmsVerificationError, SmsVerificationService


AUTHORIZATION_SECONDS = 300


def reset_token_digest(token: str) -> str:
    return sha256(token.encode()).hexdigest()


async def issue_password_reset_authorization(
    db: AsyncSession, sms: SmsVerificationService, context: SmsContext, request_id: str, proof: str,
) -> str:
    if context.purpose != SmsPurpose.PASSWORD_RESET:
        raise SmsVerificationError(SmsFailure.REAPPLY)
    binding = select(User).where(
        User.id == context.account_id,
        User.phone == context.phone,
        User.phone_binding_version == context.binding_version,
        User.phone_verified_at.is_not(None),
    )
    async with db.begin():
        if await db.scalar(binding) is None:
            raise SmsVerificationError(SmsFailure.REAPPLY)

    # Commit consumption before starting the independent authorization write.
    await sms.consume(context, request_id, proof)
    async with db.begin():
        user = await db.scalar(binding.with_for_update())
        if user is None:
            raise SmsVerificationError(SmsFailure.REAPPLY)
        await sms.lock_consumed_request(db, context, request_id)
        token = token_urlsafe(32)
        await db.execute(delete(PasswordResetAuthorization).where(
            PasswordResetAuthorization.account_id == user.id,
        ))
        await db.execute(insert(PasswordResetAuthorization).values(
            token_digest=reset_token_digest(token),
            account_id=user.id,
            binding_version=user.phone_binding_version,
            request_id=request_id,
            expires_at=func.clock_timestamp() + timedelta(seconds=AUTHORIZATION_SECONDS),
        ))
    return token
