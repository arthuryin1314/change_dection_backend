"""Contracts between the export queue and the two report services."""
from dataclasses import dataclass


@dataclass(frozen=True)
class ReportContext:
    source_key: str
    source_name: str | None
    metadata: dict


@dataclass(frozen=True)
class ReportCapture:
    snapshot: dict
    source_key: str
    source_name: str | None
