from datetime import date, datetime
from decimal import Decimal

from sqlalchemy import BigInteger, Column, Date, DateTime, ForeignKey, Integer, JSON, Numeric, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base

class Image(Base):
    __tablename__ = "images"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, index=True)
    user_id: Mapped[int] = mapped_column(BigInteger, ForeignKey("user_info.id", ondelete="CASCADE"), nullable=False)
    image_name    = Column(String(255), nullable=False)
    resolution: Mapped[Decimal | None] = mapped_column(Numeric)
    resolution_x: Mapped[Decimal | None] = mapped_column(Numeric)
    resolution_y: Mapped[Decimal | None] = mapped_column(Numeric)
    capture_date: Mapped[date | None] = mapped_column(Date)
    satellite     = Column(String(200))
    image_type    = Column(String(50))
    region_code   = Column(String(20))
    img_path: Mapped[str | None] = mapped_column(Text)
    bbox          = Column(JSON, nullable=True)
    layer_name    = Column(String(255), nullable=True)
    legacy_layer_name = Column(Text, nullable=True)
    wms_url       = Column(Text, nullable=True)
    content_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    content_sha256_size = Column(BigInteger, nullable=True)
    content_sha256_mtime_ns = Column(BigInteger, nullable=True)
    content_version: Mapped[str | None] = mapped_column(String(32), nullable=True)
    content_file_identity: Mapped[dict[str, int] | None] = mapped_column(JSON, nullable=True)
    content_mask_sha256: Mapped[str | None] = mapped_column(String(64), nullable=True)
    content_mask_identity: Mapped[dict[str, int] | None] = mapped_column(JSON, nullable=True)
    source_metadata: Mapped[dict[str, str | float | None] | None] = mapped_column(JSON(none_as_null=True))
    upload_time   = Column(DateTime, default=datetime.now)
