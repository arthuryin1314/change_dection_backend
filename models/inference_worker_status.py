"""Database-backed liveness of each inference worker process."""

from datetime import datetime

from sqlalchemy import DateTime, String
from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base


class InferenceWorkerStatus(Base):
    __tablename__ = "inference_worker_status"

    worker_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    stopped: Mapped[bool]
