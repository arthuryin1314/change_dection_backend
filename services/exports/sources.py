import hashlib
import json
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Protocol

from schemas.exports.contracts import ExportFormat


MISSING_RASTER = "缺少原始结果栅格，无法导出矢量。"


class MissingSourceRaster(ValueError):
    pass


class UnavailableSourceRaster(ValueError):
    pass


@dataclass(frozen=True)
class VectorGenerationBlock:
    status: int
    message: str
    error_code: str | None


class VectorSource(Protocol):
    @property
    def fingerprint(self) -> str: ...

    @property
    def name(self) -> str | None: ...

    @property
    def generation_block(self) -> VectorGenerationBlock | None: ...

    def generate(self, stage: Path, file_format: ExportFormat, *, checkpoint: Callable[[], None] | None = None) -> Path: ...


def fingerprint(*version_fields) -> str:
    return hashlib.sha256(json.dumps(version_fields, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
