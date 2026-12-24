"""Owner-scoped inputs and saved output for binary change detection."""
from typing import NotRequired, TypedDict

from sqlalchemy import BigInteger, ForeignKey, JSON, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base


class BinaryAreaSummary(TypedDict):
    changed_pixels: int
    changed_area_m2: float | None
    valid_area_m2: float | None
    change_ratio: float | None


class BinaryArtifactMetadata(TypedDict):
    width: int
    height: int
    crs: str
    transform: list[float]
    nodata: int
    valid_pixels: int
    changed_pixels: NotRequired[int]
    sha256: str
    areas: NotRequired[BinaryAreaSummary]


class BinaryChangeResult(Base):
    __tablename__ = "binary_change_results"
    __table_args__ = (
        UniqueConstraint("user_id", "identity_sha256", name="uq_binary_change_results_identity"),
    )

    id: Mapped[str] = mapped_column(String(32), primary_key=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("user_info.id", ondelete="CASCADE"))
    identity_sha256: Mapped[str] = mapped_column(String(64))
    inputs: Mapped[list[dict]] = mapped_column(JSON)
    model: Mapped[dict] = mapped_column(JSON)
    artifact: Mapped[BinaryArtifactMetadata | None] = mapped_column(JSON)
