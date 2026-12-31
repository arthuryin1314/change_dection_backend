"""Database-backed worker liveness and compatible local GPUs."""

from datetime import datetime
from typing import Literal, TypedDict

from sqlalchemy import DateTime, JSON, String
from sqlalchemy.orm import Mapped, mapped_column

from models.Base import Base


WorkerKind = Literal["inference", "validation"]


class WorkerGpuProfile(TypedDict):
    framework: dict[str, str]
    cuda: str | None
    dependency_sha256: list[str]
    image_digest: str | None
    devices: list[str]
    max_gpu_count: int
    max_cpu_cores: float
    max_memory_mb: int


class InferenceWorkerStatus(Base):
    __tablename__ = "inference_worker_status"

    worker_id: Mapped[str] = mapped_column(String(32), primary_key=True)
    heartbeat_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    stopped: Mapped[bool]
    worker_kind: Mapped[WorkerKind] = mapped_column(String(16), server_default="inference")
    gpu_profiles: Mapped[list[WorkerGpuProfile] | None] = mapped_column(JSON)
