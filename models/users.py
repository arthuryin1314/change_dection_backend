from datetime import datetime

from sqlalchemy import BigInteger, Boolean, DDL, DateTime, Integer, String, event, func, text
from sqlalchemy.orm import Mapped, mapped_column
from models.Base import Base


class User(Base):
    __tablename__ = "user_info"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True, autoincrement=True)
    username: Mapped[str] = mapped_column(String(50), unique=True, index=True, nullable=False)
    phone: Mapped[str] = mapped_column(String(20), unique=True, index=True, nullable=False)
    phone_verified_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    phone_binding_version: Mapped[int] = mapped_column(BigInteger, server_default=text("1"))
    password: Mapped[str] = mapped_column(String(255), nullable=False)
    token_version: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default=text("0"))
    is_admin: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False, server_default=text("false"))
    created_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        DateTime(timezone=True), server_default=func.now(), onupdate=func.now(), nullable=False
    )


# Keep automatic initialization and migrations/016_phone_verification.sql in sync.
_PHONE_BINDING_FUNCTION = """
CREATE OR REPLACE FUNCTION refresh_user_phone_binding() RETURNS trigger AS $$
BEGIN
    NEW.phone_binding_version := OLD.phone_binding_version + 1;
    IF NEW.phone_verified_at IS NOT DISTINCT FROM OLD.phone_verified_at THEN
        NEW.phone_verified_at := NULL;
    END IF;
    RETURN NEW;
END;
$$ LANGUAGE plpgsql;
"""

_PHONE_BINDING_TRIGGER = """
CREATE TRIGGER user_phone_binding_changed
BEFORE UPDATE ON user_info FOR EACH ROW
WHEN (NEW.phone IS DISTINCT FROM OLD.phone)
EXECUTE FUNCTION refresh_user_phone_binding();
"""

event.listen(User.__table__, "after_create", DDL(_PHONE_BINDING_FUNCTION).execute_if(dialect="postgresql"))
event.listen(User.__table__, "after_create", DDL(_PHONE_BINDING_TRIGGER).execute_if(dialect="postgresql"))
