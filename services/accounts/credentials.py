from asyncio import to_thread

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts import users
from models.users import User
from schemas.accounts.users import UserLoginRequest, UserUpdatePassword
from services.accounts.errors import AccountError, AccountFailure
from utils.security.jwt_utils import create_access_token
from utils.security.passwords import get_password_hash, verify_password


def issue_session_token(user: User) -> str:
    return create_access_token(user.id, user.token_version)


async def login(db: AsyncSession, request: UserLoginRequest) -> tuple[User, str]:
    candidate = await users.get_user_by_telNum(db, request.telNum)
    if candidate is None:
        raise AccountError(AccountFailure.LOGIN_ACCOUNT_NOT_FOUND)
    user_id = candidate.id
    password_hash = candidate.password
    token_version = candidate.token_version
    binding_version = candidate.phone_binding_version
    await db.commit()

    if not await to_thread(verify_password, request.password, password_hash):
        raise AccountError(AccountFailure.LOGIN_PASSWORD_INCORRECT)

    # Refresh after verification so a concurrent account update cannot turn stale credentials into a new session.
    user = await users.get_user_by_id(db, user_id, refresh=True)
    if user is None or user.phone_binding_version != binding_version:
        raise AccountError(AccountFailure.LOGIN_ACCOUNT_NOT_FOUND)
    if user.password != password_hash:
        raise AccountError(AccountFailure.LOGIN_PASSWORD_INCORRECT)
    if user.token_version != token_version:
        raise AccountError(AccountFailure.SESSION_CHANGED)
    token = issue_session_token(user)
    await db.commit()
    return user, token


async def change_password(db: AsyncSession, request: UserUpdatePassword, current_user: User) -> None:
    user_id, token_version = current_user.id, current_user.token_version
    # Refresh the authenticated ORM object after any preceding password write releases the account lock.
    user = await users.get_user_by_id(db, user_id, lock=True, refresh=True)
    if user is None:
        raise AccountError(AccountFailure.ACCOUNT_NOT_FOUND)
    if user.token_version != token_version:
        raise AccountError(AccountFailure.SESSION_CHANGED)
    if not verify_password(request.oldPassword, user.password):
        raise AccountError(AccountFailure.OLD_PASSWORD_INCORRECT)

    await users.update_password_and_revoke_sessions(db, user, get_password_hash(request.password))
    await db.commit()
