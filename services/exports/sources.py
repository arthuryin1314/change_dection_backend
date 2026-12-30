import hashlib
import json
from pathlib import Path
from typing import Protocol

from schemas.exports.contracts import ExportFormat


MISSING_RASTER = "缺少原始结果栅格，无法导出矢量。"


class MissingSourceRaster(ValueError):
    pass


class UnavailableSourceRaster(ValueError):
    pass


class VectorSource(Protocol):
    @property
    def fingerprint(self) -> str: ...

    @property
    def name(self) -> str | None: ...

    def generate(self, stage: Path, file_format: ExportFormat) -> Path: ...


def fingerprint(*version_fields) -> str:
    return hashlib.sha256(json.dumps(version_fields, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
