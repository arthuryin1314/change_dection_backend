from datetime import datetime, timedelta

from sqlalchemy import delete, func, insert, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.sms_verification import PasswordResetAuthorization


async def authorization_account_id(db: AsyncSession, digest: str) -> int | None:
    return await db.scalar(select(PasswordResetAuthorization.account_id).where(
        PasswordResetAuthorization.token_digest == digest,
    ))


async def get_authorization(db: AsyncSession, digest: str) -> PasswordResetAuthorization | None:
    return await db.get(PasswordResetAuthorization, digest)


async def delete_authorizations(db: AsyncSession, account_id: int) -> None:
    await db.execute(delete(PasswordResetAuthorization).where(PasswordResetAuthorization.account_id == account_id))


async def create_authorization(
    db: AsyncSession, digest: str, account_id: int, binding_version: int, request_id: str, duration: timedelta,
) -> None:
    await db.execute(insert(PasswordResetAuthorization).values(
        token_digest=digest,
        account_id=account_id,
        binding_version=binding_version,
        request_id=request_id,
        expires_at=func.clock_timestamp() + duration,
    ))


async def database_time(db: AsyncSession) -> datetime:
    return (await db.execute(select(func.clock_timestamp()))).scalar_one()
