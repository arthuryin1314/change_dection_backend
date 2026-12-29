"""Validate an official offline snapshot, then publish it as one database transaction."""

from datetime import date
from pathlib import Path
from typing import Literal, Self

from pydantic import BaseModel, Field, model_validator
from sqlalchemy.ext.asyncio import AsyncSession

from crud.administrative_division.catalog import division_count, publish_divisions
from models.administrative_divisions import AdministrativeDivision


DEFAULT_SNAPSHOT = Path(__file__).with_name("data") / "2025-12-31.json"


class DivisionSource(BaseModel):
    provider: str = Field(min_length=1, max_length=128)
    source_url: str = Field(min_length=1, max_length=256, pattern=r"^https://")


class SnapshotDivision(BaseModel):
    code: str = Field(pattern=r"^[0-9]{6}$")
    name: str = Field(min_length=1, max_length=64)
    parent_code: str | None = Field(pattern=r"^[0-9]{6}$")
    level: Literal[1, 2, 3]
    source: DivisionSource | None = None


class DivisionSnapshot(DivisionSource):
    version: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$")
    updated_at: date
    divisions: list[SnapshotDivision] = Field(min_length=1)

    @model_validator(mode="after")
    def validate_hierarchy(self) -> Self:
        date.fromisoformat(self.version)
        divisions = {division.code: division for division in self.divisions}
        if len(divisions) != len(self.divisions):
            raise ValueError("区划代码重复")
        if {division.level for division in self.divisions} != {1, 2, 3}:
            raise ValueError("快照必须包含省级、地级与县级条目")
        for division in self.divisions:
            code = division.code
            code_level = 1 if code.endswith("0000") else 2 if code.endswith("00") else 3
            if division.level != code_level or division.name.strip() != division.name:
                raise ValueError(f"无效的区划代码层级或名称：{division.code}")
            if division.level == 1:
                if division.parent_code is not None:
                    raise ValueError(f"省级区划 {code} 不应有上级")
                continue
            prefecture = code[:4] + "00"
            expected_parent = prefecture if division.level == 3 and prefecture in divisions else code[:2] + "0000"
            if expected_parent not in divisions or division.parent_code != expected_parent:
                raise ValueError(f"区划 {division.code} 的上级代码无效：{division.parent_code}")
        return self


def read_snapshot(path: Path = DEFAULT_SNAPSHOT) -> DivisionSnapshot:
    return DivisionSnapshot.model_validate_json(path.read_bytes())


async def initialize_divisions(session: AsyncSession, snapshot_path: Path | None = None) -> int:
    """Import the bundled or supplied snapshot. The caller owns commit and rollback."""
    if snapshot_path is None:
        # Startup trusts the bundled version after its first atomic import. The explicit CLI always validates.
        existing = await division_count(session, DEFAULT_SNAPSHOT.stem)
        if existing:
            return existing

    snapshot = read_snapshot(snapshot_path if snapshot_path is not None else DEFAULT_SNAPSHOT)
    records: dict[str, AdministrativeDivision] = {}
    for entry in sorted(snapshot.divisions, key=lambda division: division.level):
        full_name = entry.name
        if entry.parent_code is not None:
            full_name = records[entry.parent_code].full_name + full_name
        source = entry.source or snapshot
        records[entry.code] = AdministrativeDivision(
            code=entry.code, name=entry.name, parent_code=entry.parent_code, level=entry.level,
            full_name=full_name, version=snapshot.version, updated_at=snapshot.updated_at,
            provider=source.provider, source_url=source.source_url,
        )
    await publish_divisions(session, snapshot.version, list(records.values()))
    return len(records)
