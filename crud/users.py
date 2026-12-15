from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession
from models.users import User
from sqlalchemy import select, update
from schemas.users import UserRequest, UserUpdateRequest
from utils.security import get_password_hash, verify_password
from utils.jwt_utils import create_access_token


async def get_user_by_username(db:AsyncSession,username:str):
    query = select(User).where(User.username == username)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def get_user_by_telNum(db:AsyncSession,telNum:str):
    query = select(User).where(User.phone == telNum)
    result = await db.execute(query)
    return result.scalar_one_or_none()


async def get_user_by_id(db: AsyncSession, user_id: int, *, lock: bool = False):
    query = select(User).where(User.id == user_id)
    if lock:
        query = query.with_for_update()
    result = await db.execute(query)
    return result.scalar_one_or_none()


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


async def create_user(db: AsyncSession, user_data: UserRequest, *, phone_verified_at: datetime) -> User:
    hashed_password = get_password_hash(user_data.password)
    user = User(
        username=user_data.name, password=hashed_password, phone=user_data.telNum, is_admin=user_data.is_admin,
        phone_verified_at=phone_verified_at,
    )
    db.add(user)
    await db.flush()
    return user


async def create_token(db:AsyncSession,user_id:int):
    """
    当前登录态直接签发 JWT，并把 user.token_version 写入 token。
    """
    query = select(User).where(User.id == user_id)
    result = await db.execute(query)
    user = result.scalar_one_or_none()
    if not user:
        raise ValueError("用户不存在")
    return create_access_token(user.id, user.token_version)


async def update_user_info(db: AsyncSession, user_info: UserUpdateRequest, user_id: int) -> User | None:
    stmt = (
        update(User)
        .where(User.id == user_id)
        .values(username=user_info.username)
        .returning(User)
        .execution_options(populate_existing=True)
    )
    return (await db.execute(stmt)).scalar_one_or_none()


async def check_old_password(
        db:AsyncSession,
        old_password:str,
        user_id:int
):
    query = select(User).where(User.id == user_id)
    result = await db.execute(query)
    db_user = result.scalar_one_or_none()
    if db_user is None:
        return None
    return verify_password(old_password, db_user.password)

async def update_password(
        db:AsyncSession,
        new_password:str,
        user_id:int
):
    query = select(User).where(User.id == user_id)
    result = await db.execute(query)
    db_user = result.scalar_one_or_none()
    if db_user:
        db_user.password = get_password_hash(new_password)
        await db.flush()
        return True
    return False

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

async def delete_user(db:AsyncSession,user_id:int):
    db_user = await get_user_by_id(db, user_id)
    if not db_user:
        return None

    await db.delete(db_user)
    await db.flush()

    return {"user_id": user_id}
