"""Public search and offline publication of the official division snapshot."""

import asyncio
from collections import Counter
from datetime import date
import json
import os
from uuid import uuid4

import pytest
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateSchema, DropSchema

from crud.administrative_division.catalog import find_division, search_divisions
from models.administrative_divisions import AdministrativeDivision
from services.administrative_division.catalog import DEFAULT_SNAPSHOT, initialize_divisions, read_snapshot


def test_official_snapshot_preserves_hierarchy_and_2025_changes():
    snapshot = read_snapshot()
    divisions = {division.code: division for division in snapshot.divisions}

    assert snapshot.version == "2025-12-31"
    assert snapshot.updated_at == date(2026, 12, 29)
    assert snapshot.source_url == "https://dmfw.mca.gov.cn/XzqhVersionPublish.html"
    assert {"710000", "810000", "820000"} <= divisions.keys()
    assert Counter(division.level for division in snapshot.divisions) == {1: 34, 2: 333, 3: 2845}
    assert divisions["320612"].parent_code == "320600"
    assert divisions["110105"].parent_code == "110000"
    assert divisions["429004"].parent_code == "420000"
    assert divisions["441900"].level == 2
    assert divisions["500157"].name == "两江新区"
    assert {"500105", "500112", "110100"}.isdisjoint(divisions)


@pytest.mark.parametrize("change", ["duplicate-code", "skipped-parent", "town-level"])
def test_invalid_snapshot_is_rejected_offline(tmp_path, change):
    data = json.loads(DEFAULT_SNAPSHOT.read_text(encoding="utf-8"))
    if change == "duplicate-code":
        data["divisions"].append(data["divisions"][0])
    elif change == "skipped-parent":
        district = next(division for division in data["divisions"] if division["code"] == "320612")
        district["parent_code"] = "320000"
    else:
        data["divisions"][0]["level"] = 4
    invalid = tmp_path / "invalid.json"
    invalid.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")

    with pytest.raises(ValueError):
        read_snapshot(invalid)


@pytest.mark.postgres
@pytest.mark.usefixtures("isolated_postgres")
def test_search_and_publishing_in_isolated_postgres(tmp_path):
    async def exercise():
        schema = "division_catalog_" + uuid4().hex
        engine = create_async_engine(
            os.environ["DATABASE_URL"],
            poolclass=NullPool,
            connect_args={"server_settings": {"search_path": schema}},
        )
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        try:
            async with engine.begin() as connection:
                await connection.execute(CreateSchema(schema))
                await connection.run_sync(AdministrativeDivision.__table__.create)

            async with sessions.begin() as session:
                await initialize_divisions(session)
            async with sessions.begin() as session:
                await initialize_divisions(session)
                for query, code, full_name in [
                    ("江苏省", "320000", "江苏省"),
                    ("320600", "320600", "江苏省南通市"),
                    ("南通 通州区", "320612", "江苏省南通市通州区"),
                    ("110105", "110105", "北京市朝阳区"),
                    ("429004", "429004", "湖北省仙桃市"),
                ]:
                    results = await search_divisions(session, query)
                    assert (results[0].code, results[0].full_name) == (code, full_name)
                duplicate_names = await search_divisions(session, "朝阳区")
                assert {row.full_name for row in duplicate_names if row.name == "朝阳区"} == {
                    "北京市朝阳区", "吉林省长春市朝阳区",
                }
                assert await search_divisions(session, "%_") == []
                assert len(await search_divisions(session, "")) == 34

            data = json.loads(DEFAULT_SNAPSHOT.read_text(encoding="utf-8"))
            data["version"] = data["updated_at"] = "2099-12-31"
            tongzhou = next(division for division in data["divisions"] if division["code"] == "320612")
            tongzhou["name"] = "隔离验收区"
            newer = tmp_path / "future.json"
            newer.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            async with sessions.begin() as session:
                await initialize_divisions(session, newer)
            async with sessions.begin() as session:
                await initialize_divisions(session, newer)
            tongzhou["name"] = "同一版本的另一份名称"
            newer.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
            with pytest.raises(ValueError, match="已存在且内容不同"):
                async with sessions.begin() as session:
                    await initialize_divisions(session, newer)
            async with sessions() as session:
                new = await search_divisions(session, "320612", limit=1)
                assert [(row.name, row.version) for row in new] == [("隔离验收区", "2099-12-31")]
                old = await find_division(session, "320612", "2025-12-31")
                assert old is not None and old.name == "通州区"
        finally:
            try:
                async with engine.begin() as connection:
                    await connection.execute(DropSchema(schema, cascade=True, if_exists=True))
            finally:
                await engine.dispose()

    asyncio.run(exercise())
