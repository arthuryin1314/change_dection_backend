from datetime import datetime

from sqlalchemy import BigInteger, DateTime, ForeignKey, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base


class SmsSendCooldown(Base):
    __tablename__ = "sms_send_cooldowns"

    scope_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    retry_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class SmsVerification(Base):
    __tablename__ = "sms_verifications"

    phone_key: Mapped[str] = mapped_column(String(64), primary_key=True)
    purpose: Mapped[str] = mapped_column(String(20), primary_key=True)
    request_id: Mapped[str] = mapped_column(String(32))
    account_id: Mapped[int | None] = mapped_column(Integer)
    binding_version: Mapped[int | None] = mapped_column(BigInteger)
    scheme: Mapped[str] = mapped_column(String(20))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    status: Mapped[str] = mapped_column(String(10))
    wrong_attempts: Mapped[int] = mapped_column(Integer)
    code_digest: Mapped[str | None] = mapped_column(String(64))
    result_digest: Mapped[str | None] = mapped_column(String(64))


class PasswordResetAuthorization(Base):
    __tablename__ = "password_reset_authorizations"

    token_digest: Mapped[str] = mapped_column(String(64), primary_key=True)
    account_id: Mapped[int] = mapped_column(ForeignKey("user_info.id", ondelete="CASCADE"), index=True)
    binding_version: Mapped[int] = mapped_column(BigInteger)
    request_id: Mapped[str] = mapped_column(String(32))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
