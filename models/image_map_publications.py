from typing import Literal
from uuid import UUID

from sqlalchemy import JSON, CheckConstraint, ForeignKey, Index, String, Text, UniqueConstraint, text
from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base


PublicationStatus = Literal["pending", "publishing", "ready", "failed", "cancelled"]
SidecarFiles = dict[str, list[int] | Literal["unverified"] | None]


class ImageMapPublication(Base):
    __tablename__ = "image_map_publications"
    __table_args__ = (
        UniqueConstraint("image_id", "content_version", name="uq_image_map_publication_version"),
        CheckConstraint(
            "status IN ('pending', 'publishing', 'ready', 'failed', 'cancelled')",
            name="ck_image_map_publication_status",
        ),
        CheckConstraint("attempts BETWEEN 0 AND 2", name="ck_image_map_publication_attempts"),
        Index("ix_image_map_publications_user_status", "user_id", "status"),
        Index("ix_image_map_publications_active_source", "source_path", postgresql_where=text("status = 'publishing'")),
    )

    id: Mapped[UUID] = mapped_column(primary_key=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("user_info.id", ondelete="CASCADE"))
    # Keep the batch for late worker completion and message accounting after image deletion.
    image_id: Mapped[int]
    content_version: Mapped[str] = mapped_column(String(32))
    source_path: Mapped[str] = mapped_column(Text)
    status: Mapped[PublicationStatus] = mapped_column(String(16), server_default=text("'pending'"))
    attempts: Mapped[int] = mapped_column(server_default=text("0"))
    error: Mapped[str | None] = mapped_column(Text)
    sidecars: Mapped[SidecarFiles | None] = mapped_column(JSON(none_as_null=True))
