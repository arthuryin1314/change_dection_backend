import asyncio
from datetime import datetime, timedelta

import pytest
from sqlalchemy import event

from models.images import BoundaryFile, Image
from tests.support.accounts import LEGACY_PASSWORD, VERIFIED_PHONE, authorization, login
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


@pytest.fixture
def image_catalog(account_database):
    client, _, _, sessions = account_database
    owner = login(client, VERIFIED_PHONE)
    other = login(client, "13900000072", LEGACY_PASSWORD)

    async def seed_images():
        async with sessions.begin() as db:
            now = datetime.now()
            latest = Image(user_id=owner["userInfo"]["id"], image_name="新影像 100%", upload_time=now)
            latest.boundary_files = [
                BoundaryFile(file_prefix="empty"),
                BoundaryFile(file_prefix="boundary", shp_path="uploads/shp/boundary.shp"),
            ]
            other_image = Image(
                user_id=other["userInfo"]["id"], image_name="另一账号 100%", upload_time=now + timedelta(seconds=1),
            )
            db.add_all([latest, other_image])

    asyncio.run(seed_images())
    return client, sessions, authorization(owner)


@pytest.mark.parametrize(("params", "items", "total", "query_count"), [
    pytest.param(
        {}, [("新影像 100%", "uploads/shp/boundary.shp"), ("升级前已有影像", None)], 2, 2,
        id="short-first-page",
    ),
    pytest.param({"pageSize": 1}, [("新影像 100%", "uploads/shp/boundary.shp")], 2, 3, id="full-first-page"),
    pytest.param({"page": 2, "pageSize": 1}, [("升级前已有影像", None)], 2, 3, id="later-page"),
    pytest.param({"page": 3, "pageSize": 1}, [], 2, 3, id="past-last-page"),
    pytest.param({"keyword": "%"}, [("新影像 100%", "uploads/shp/boundary.shp")], 1, 2, id="escaped-search"),
    pytest.param({"keyword": "另一账号"}, [], 0, 2, id="empty-owned-page"),
])
def test_image_catalog_preserves_pagination_and_owner_with_fewer_queries(image_catalog, params, items, total, query_count):
    client, sessions, headers = image_catalog
    engine = sessions.kw["bind"].sync_engine
    statements = []

    def record_statement(_conn, _cursor, statement, _parameters, _context, _executemany):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", record_statement)
    try:
        response = client.get("/api/images", params=params, headers=headers)
    finally:
        event.remove(engine, "before_cursor_execute", record_statement)

    assert response.status_code == 200
    data = response.json()["data"]
    assert [(image["image_name"], image["shp_path"]) for image in data["items"]] == items
    assert data["total"] == total
    assert len(statements) == query_count, statements
