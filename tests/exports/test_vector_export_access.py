from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager

import fiona
import pytest
from shapely.geometry import shape

from tests.support.identification import seed_legacy_result
from tests.support.vector_exports import VECTOR_URL, process_export, vector_request


pytestmark = [
    pytest.mark.postgres,
    pytest.mark.parametrize("inference_env", ["orm"], indirect=True),
]


def test_first_parallel_downloads_work_without_a_browser_session_cookie(inference_env):
    from utils.security.browser_session import BROWSER_COOKIE
    from utils.security.passwords import get_password_hash

    env = inference_env
    client = env.client
    result_id = seed_legacy_result(env, status="SUCCEEDED")
    items = [process_export(env, vector_request("identification", result_id, fmt)) for fmt in ("gpkg", "shp")]
    paths = [f"/api/exports/{item['id']}/download" for item in items]

    # The browser sends both requests before it has any browser-session cookie.
    with ThreadPoolExecutor(2) as threads:
        grants = list(threads.map(lambda path: client.post(path, headers={"Cookie": ""}), paths))
    assert [grant.status_code for grant in grants] == [200, 200]
    urls = [grant.json()["data"]["url"] for grant in grants]
    for file_format, url in zip(("gpkg", "shp"), urls, strict=True):
        downloaded = client.get(url)
        assert downloaded.status_code == 200, downloaded.text
        path = env.root / ("identification.gpkg" if file_format == "gpkg" else "identification.zip")
        path.write_bytes(downloaded.content)
        vector_path = str(path) if file_format == "gpkg" else f"zip://{path.as_posix()}!identification.shp"
        with fiona.open(vector_path) as layer:
            assert layer.crs.to_epsg() == 4326
            feature, = layer
            geometry = shape(feature.geometry)
            if geometry.geom_type == "MultiPolygon":
                geometry, = geometry.geoms
            assert geometry.bounds == pytest.approx((121, 31.99993, 121.00009, 32), abs=1e-10)
            hole, = geometry.interiors
            assert hole.bounds == pytest.approx((121.00002, 31.99998, 121.00003, 31.99999), abs=1e-10)
            assert feature.properties["class_name"] == "水系"
            assert feature.properties["area_m2"] == pytest.approx(65.0, abs=0.1)
    assert [client.get(url).status_code for url in urls] == [401, 401]
    assert all("HttpOnly" in grant.headers["set-cookie"] for grant in grants)
    assert BROWSER_COOKIE not in client.cookies

    pending = client.post(paths[0]).json()["data"]["url"]
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE user_info SET password=%s WHERE id=%s", (get_password_hash("fixture90"), env.user.id))
    login = client.post("/api/users/login", json={"telNum": "13900000060", "password": "fixture90"})
    assert login.status_code == 200, login.text
    assert client.cookies.get(BROWSER_COOKIE)
    assert client.get(pending).status_code == 401
    current = client.post(paths[0]).json()["data"]["url"]
    assert client.get(current).status_code == 200


def test_download_hash_uses_disk_slot_after_releasing_database_transaction(inference_env, monkeypatch):
    from config.db_config import get_db
    from services.exports import downloads
    from services.resource.heavy_tasks import heavy_tasks

    env = inference_env
    item = process_export(env, vector_request("identification", seed_legacy_result(env, status="SUCCEEDED")))
    session = None
    disk_slot_active = False

    async def request_database():
        nonlocal session
        async with env.sessions() as db:
            session = db
            yield db

    real_slot = heavy_tasks.slot
    real_hash = downloads.resolve_stable_content_sha256

    @asynccontextmanager
    async def observe_slot(resource, user_id):
        nonlocal disk_slot_active
        assert resource == "disk" and user_id == env.user.id
        assert session is not None and not session.in_transaction()
        async with real_slot(resource, user_id) as slot:
            disk_slot_active = True
            try:
                yield slot
            finally:
                disk_slot_active = False

    def observe_hash(path):
        assert disk_slot_active
        return real_hash(path)

    monkeypatch.setitem(env.client.app.dependency_overrides, get_db, request_database)
    monkeypatch.setattr(heavy_tasks, "slot", observe_slot)
    monkeypatch.setattr(downloads, "resolve_stable_content_sha256", observe_hash)
    response = env.client.post(f"/api/exports/{item['id']}/download")
    assert response.status_code == 200, response.text


def test_task_and_export_details_agree_when_source_result_changes(inference_env):
    env = inference_env
    result_id = seed_legacy_result(env, status="SUCCEEDED")
    received = env.client.post(VECTOR_URL, json=vector_request("identification", result_id))
    assert received.status_code == 202, received.text
    export_path = f"/api/exports/{received.json()['data']['id']}"
    tasks = env.client.get("/api/tasks?kind=vector_export")
    (task,) = tasks.json()["data"]["items"]
    task_path = f"/api/tasks/{task['id']}"
    assert env.client.get(task_path).json()["data"]["export_item"]["status"] == "queued"

    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE classification_results SET completed_at=now() WHERE id=%s", (result_id,))
    export = env.client.get(export_path).json()["data"]
    assert export["status"] == "unavailable"
    detail = env.client.get(task_path).json()["data"]
    assert detail["export_item"] == export
