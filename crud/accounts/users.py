from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession
from models.users import User
from sqlalchemy import select, update
from schemas.accounts.users import UserUpdateRequest


async def get_user_by_username(db:AsyncSession,username:str):
    query = select(User).where(User.username == username)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def get_user_by_telNum(db:AsyncSession,telNum:str):
    query = select(User).where(User.phone == telNum)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def get_user_by_id(db: AsyncSession, user_id: int, *, lock: bool = False, refresh: bool = False) -> User | None:
    query = select(User).where(User.id == user_id)
    if lock:
        query = query.with_for_update()
    if refresh:
        query = query.execution_options(populate_existing=True)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def lock_user_admin_status(db: AsyncSession, user_id: int) -> bool | None:
    return await db.scalar(select(User.is_admin).where(User.id == user_id).with_for_update())


async def keep_user_for_owned_write(db: AsyncSession, user_id: int) -> bool:
    statement = select(User.id).where(User.id == user_id).with_for_update(read=True, key_share=True)
    return await db.scalar(statement) is not None


async def get_user_versions(db: AsyncSession, user_id: int) -> tuple[int, int] | None:
    result = await db.execute(select(User.token_version, User.phone_binding_version).where(User.id == user_id))
    versions = result.one_or_none()
    if versions is None:
        return None
    return versions.token_version, versions.phone_binding_version


async def get_verified_binding(
    db: AsyncSession, account_id: int | None, phone: str, binding_version: int | None, *, lock: bool = False,
) -> User | None:
    query = select(User).where(
        User.id == account_id,
        User.phone == phone,
        User.phone_binding_version == binding_version,
        User.phone_verified_at.is_not(None),
    )
    if lock:
        query = query.with_for_update()
    return await db.scalar(query)


async def list_user_accounts(db: AsyncSession, is_admin: bool | None) -> list[dict[str, int | str | bool]]:
    query = select(User.id, User.username, User.is_admin).order_by(User.id)
    if is_admin is not None:
        query = query.where(User.is_admin.is_(is_admin))
    result = await db.execute(query)
    return [dict(row) for row in result.mappings()]


async def promote_user(db: AsyncSession, user_id: int) -> bool:
    user = await get_user_by_id(db, user_id, lock=True)
    if user is None:
        return False
    user.is_admin = True
    return True


async def create_user(
    db: AsyncSession, username: str, password_hash: str, phone: str, is_admin: bool, *, phone_verified_at: datetime,
) -> User:
    user = User(
        username=username, password=password_hash, phone=phone, is_admin=is_admin,
        phone_verified_at=phone_verified_at,
    )
    db.add(user)
    await db.flush()
    return user


async def update_user_info(db: AsyncSession, user_info: UserUpdateRequest, user_id: int) -> User | None:
    stmt = (
        update(User)
        .where(User.id == user_id)
        .values(username=user_info.username)
        .returning(User)
        .execution_options(populate_existing=True)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def update_phone(db: AsyncSession, user_id: int, phone: str, phone_verified_at: datetime) -> User:
    stmt = (
        update(User).where(User.id == user_id)
        .values(phone=phone, phone_verified_at=phone_verified_at)
        .returning(User).execution_options(populate_existing=True)
    )
    return (await db.execute(stmt)).scalar_one()


async def clear_user_token(db:AsyncSession,user_id:int):
    """通过递增 token_version 让该用户历史 JWT 全部失效。"""
    stmt = (
        update(User)
        .where(User.id == user_id)
        .values(token_version=User.token_version + 1)
        .returning(User.id)
    )
    result = await db.execute(stmt)
    return result.scalar_one_or_none() is not None


async def update_password_and_revoke_sessions(db: AsyncSession, user: User, password_hash: str) -> None:
    user.password = password_hash
    await clear_user_token(db, user.id)


async def delete_user(db:AsyncSession,user_id:int):
    db_user = await get_user_by_id(db, user_id)
    if not db_user:
        return None

    await db.delete(db_user)
    await db.flush()

    return {"user_id": user_id}
