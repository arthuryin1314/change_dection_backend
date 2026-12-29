"""Versioned public administrative division catalog."""

from datetime import date

from sqlalchemy import CheckConstraint, SmallInteger, String
from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base


class AdministrativeDivision(Base):
    __tablename__ = "administrative_divisions"
    __table_args__ = (
        CheckConstraint("level BETWEEN 1 AND 3", name="ck_administrative_division_level"),
    )

    version: Mapped[str] = mapped_column(String(32), primary_key=True)
    code: Mapped[str] = mapped_column(String(6), primary_key=True)
    name: Mapped[str] = mapped_column(String(64))
    full_name: Mapped[str] = mapped_column(String(256))
    parent_code: Mapped[str | None] = mapped_column(String(6))
    level: Mapped[int] = mapped_column(SmallInteger)
    provider: Mapped[str] = mapped_column(String(128))
    source_url: Mapped[str] = mapped_column(String(256))
    updated_at: Mapped[date]
