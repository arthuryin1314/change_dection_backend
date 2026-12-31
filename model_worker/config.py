"""Operator-owned, exact dependency approvals. Never read from model packages."""
import json
from pathlib import Path
from typing import Annotated

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, model_validator

from schemas.model.manifest import Framework, ModelManifest

Digest = Annotated[str, StringConstraints(pattern=r"^sha256:[0-9a-f]{64}$")]
Hash = Annotated[str, StringConstraints(pattern=r"^[0-9a-f]{64}$")]


class RuntimeEnvironment(BaseModel):
    image_digest: Digest | None
    framework: Framework
    cuda: str | None
    dependency_sha256: list[Hash] = Field(min_length=1)

    def matches(
        self, framework: Framework, cuda: str | None, dependency_sha256: str | None, pinned_digest: str | None,
    ) -> bool:
        return (self.framework == framework and self.cuda == cuda and dependency_sha256 in self.dependency_sha256
                and (pinned_digest is None or self.image_digest in (None, pinned_digest)))


class RuntimeProfile(RuntimeEnvironment):
    model_config = ConfigDict(extra="forbid")
    id: str
    build_context: Path | None = None
    architectures: list[str]
    minimum_driver: dict[str, str]
    minimum_free_mb: int = Field(ge=0)

    @model_validator(mode="after")
    def needs_image_or_build(self):
        if self.image_digest is None and self.build_context is None:
            raise ValueError("运行环境必须提供已批准镜像或受控离线构建目录")
        return self


class WorkerConfig(BaseModel):
    model_config = ConfigDict(extra="forbid")
    profiles: list[RuntimeProfile] = Field(min_length=1)
    timeout_seconds: float = Field(default=120, gt=0, le=3600)
    build_timeout_seconds: float = Field(default=600, gt=0, le=7200)
    max_cpu_cores: float = Field(default=16, gt=0)
    max_memory_mb: int = Field(default=16384, gt=0)
    max_gpu_count: int = Field(default=1, ge=0)
    shm_mb: int = Field(default=64, gt=0, le=1024)
    pids_limit: int = Field(default=128, gt=0, le=1024)
    max_output_mb: int = Field(default=4096, gt=0, le=1048576)

    def matching_profiles(
        self, manifest: ModelManifest, dependency_sha256: str | None, pinned_digest: str | None,
    ) -> list[RuntimeProfile]:
        return [profile for profile in self.profiles
                if profile.matches(manifest.framework, manifest.cuda, dependency_sha256, pinned_digest)]

    @classmethod
    def read(cls, path: Path):
        config = cls.model_validate(json.loads(path.read_text(encoding="utf-8-sig")))
        for profile in config.profiles:
            if profile.build_context is not None:
                profile.build_context = (path.resolve().parent / profile.build_context).resolve()
        return config
