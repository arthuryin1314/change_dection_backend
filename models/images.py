from sqlalchemy import Column, Integer, String, Date, Text, DateTime, ForeignKey,Numeric, BigInteger, JSON
from datetime import datetime
from models.Base import Base

class Image(Base):
    __tablename__ = "images"

    id            = Column(Integer, primary_key=True, index=True)
    user_id       = Column(BigInteger, ForeignKey("user_info.id", ondelete="CASCADE"), nullable=False)
    image_name    = Column(String(255), nullable=False)
    resolution    = Column(Numeric(10, 4))
    capture_date  = Column(Date)
    satellite     = Column(String(200))
    image_type    = Column(String(50))
    region_code   = Column(String(20))
    img_path      = Column(Text)
    bbox          = Column(JSON, nullable=True)
    layer_name    = Column(String(255), nullable=True)
    wms_url       = Column(Text, nullable=True)
    content_sha256 = Column(String(64), nullable=True)
    content_sha256_size = Column(BigInteger, nullable=True)
    content_sha256_mtime_ns = Column(BigInteger, nullable=True)
    upload_time   = Column(DateTime, default=datetime.now)
