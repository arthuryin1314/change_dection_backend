import asyncio
import os
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Event
from types import SimpleNamespace

from fastapi.testclient import TestClient
import pytest

from tests.support.identification import seed_legacy_result
from tests.support.vector_exports import VECTOR_URL, process_export, vector_request


REQUEST = {"source": "identification", "result_id": "6ca0dce3d0c34566b82cce76d5b3ec7c", "format": "gpkg"}


def test_vector_export_endpoints_require_owner_authentication():
    from main import app

    client = TestClient(app)
    assert client.post(VECTOR_URL, json=REQUEST).status_code == 401
    assert client.get(VECTOR_URL, params=REQUEST).status_code == 401
    assert client.get("/api/exports/1").status_code == 401
    assert client.post("/api/exports/1/download").status_code == 401
    assert client.get("/api/exports/1/download/file/claim").status_code == 401


def test_generation_admission_preserves_the_source_blocking_error():
    from services.exports import artifacts
    from services.exports.sources import VectorGenerationBlock

    block = VectorGenerationBlock(status=409, message="该来源仍在准备栅格。", error_code="SOURCE_PREPARING")
    source = SimpleNamespace(generation_block=block)

    with pytest.raises(artifacts.ExportError) as rejected:
        artifacts.require_generation_available(source)

    assert (rejected.value.status, str(rejected.value), rejected.value.error_code) == (
        409, "该来源仍在准备栅格。", "SOURCE_PREPARING",
    )


@pytest.mark.postgres
def test_history_deletion_requires_review_of_vector_work_added_after_preview(inference_env):
    env = inference_env
    client = env.client
    result_id = seed_legacy_result(env, status="SUCCEEDED")
    history = "/api/identification-results/history"
    selected = {"result_ids": [result_id]}
    old = client.post(f"{history}/delete-preview", json=selected).json()["data"]
    request = vector_request("identification", result_id, "shp")
    queued = client.post(VECTOR_URL, json=request)
    assert queued.status_code == 202, queued.text
    export = queued.json()["data"]

    rejected = client.post(f"{history}/delete-confirm", json={"confirmation_token": old["confirmation_token"]})
    assert rejected.status_code == 409, rejected.text
    conflict = rejected.json()["data"]
    assert conflict["error_code"] == "HISTORY_DELETE_PREVIEW_CHANGED"
    fresh = conflict["preview"]
    (impact,) = [item for item in fresh["impacts"] if item["kind"] == "vector_export"]
    assert (impact["result_id"], impact["id"], impact["action"], impact["format"]) == (
        result_id, export["id"], "stop", "shp",
    )
    assert client.get(VECTOR_URL, params=request).json()["data"]["status"] == "queued"
    assert client.post(f"{history}/delete-confirm", json={
        "confirmation_token": fresh["confirmation_token"],
    }).json()["data"]["deleted_ids"] == [result_id]
    assert client.get(VECTOR_URL, params=request).status_code == 404


@pytest.mark.postgres
def test_active_vector_transfer_blocks_account_closure_until_response_finishes(inference_env, monkeypatch):
    from router.exports.responses import LeasedDownload

    client = inference_env.client
    result_id = seed_legacy_result(inference_env, status="SUCCEEDED")
    queued = client.post(VECTOR_URL, json=vector_request("identification", result_id, "shp"))
    assert queued.status_code == 202, queued.text
    export_id = queued.json()["data"]["id"]
    assert client.portal.call(client.app.state.vector_exports.process_next)
    granted = client.post(f"/api/exports/{export_id}/download")
    assert granted.status_code == 200, granted.text
    download_url = granted.json()["data"]["url"]
    started, resume = Event(), Event()
    send_file = LeasedDownload.__call__

    async def wait_in_transfer(self, scope, receive, send):
        async def observe(message):
            if message["type"] == "http.response.start":
                started.set()
                assert await asyncio.to_thread(resume.wait, 10)
            await send(message)

        await send_file(self, scope, receive, observe)

    monkeypatch.setattr(LeasedDownload, "__call__", wait_in_transfer)
    with ThreadPoolExecutor() as threads:
        transferring = threads.submit(client.get, download_url)
        try:
            assert started.wait(10)
            blocked = client.delete("/api/users/deleteUser")
            assert blocked.status_code == 409 and "download_transfer" in blocked.text, blocked.text
        finally:
            resume.set()
        assert transferring.result(timeout=10).status_code == 200
    assert "download_transfer" not in client.get("/api/users/deleteUser").text


@pytest.mark.postgres
def test_queue_deduplication_recovery_and_single_use_native_download(inference_env):
    from services.exports.lifecycle import VectorExportLifecycle
    from tests.support.inference import switch_owner
    from utils.security.get_user_by_token import get_current_user
    from utils.security.jwt_utils import create_access_token
    from utils.security.passwords import get_password_hash

    env = inference_env
    client = env.client
    result_id = seed_legacy_result(env, status="SUCCEEDED")
    payload = vector_request("identification", result_id, "shp")
    client.app.dependency_overrides.pop(get_current_user)
    initial_user = env.user.id
    client.headers["Authorization"] = f"Bearer {create_access_token(initial_user)}"
    assert client.get(VECTOR_URL, params=payload).json()["data"] is None
    assert client.get(f"/api/identification-results/{result_id}/vector?format=shp").status_code == 410

    with ThreadPoolExecutor(2) as threads:
        submissions = list(threads.map(lambda _: client.post(VECTOR_URL, json=payload), range(2)))
    assert sorted(response.status_code for response in submissions) == [200, 202]
    rows = [response.json()["data"] for response in submissions]
    assert {row["created"] for row in rows} == {True, False}
    assert {row["status"] for row in rows} == {"queued"}
    export_id = rows[0]["id"]
    assert {row["id"] for row in rows} == {export_id}
    path = f"/api/exports/{export_id}"
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE vector_exports SET status='running' WHERE id=%s", (export_id,))
    restarted = VectorExportLifecycle(env.sessions)
    client.portal.call(restarted.recover)
    assert client.get(path).json()["data"]["status"] == "queued"
    assert client.portal.call(restarted.process_next)
    ready = client.get(path).json()["data"]
    assert ready["status"] == "ready" and ready["size_bytes"] > 0
    assert timedelta(hours=23, minutes=59) < datetime.fromisoformat(ready["expires_at"]) - datetime.now(timezone.utc)
    assert client.post(VECTOR_URL, json=payload).json()["data"]["id"] == export_id

    first_grant = client.post(f"{path}/download")
    second_grant = client.post(f"{path}/download")
    assert first_grant.status_code == second_grant.status_code == 200
    assert any("HttpOnly" in value and "Max-Age=60" in value for value in first_grant.headers.get_list("set-cookie"))
    first_url = first_grant.json()["data"]["url"]
    second_url = second_grant.json()["data"]["url"]
    assert first_url != second_url
    with TestClient(client.app) as other_browser:
        assert other_browser.get(first_url).status_code == 401
    first = client.get(first_url)
    assert first.status_code == 200 and first.headers["content-type"] == "application/zip"
    assert len(first.content) == ready["size_bytes"]
    assert client.get(first_url).status_code == 401
    assert client.get(second_url).content == first.content

    unused_url = client.post(f"{path}/download").json()["data"]["url"]
    assert client.post("/api/users/logout").status_code == 200
    assert client.get(unused_url).status_code == 401
    client.headers["Authorization"] = f"Bearer {create_access_token(initial_user, 1)}"
    pending_url = client.post(f"{path}/download").json()["data"]["url"]
    switch_owner(env)
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE user_info SET password=%s WHERE id=%s", (get_password_hash("fixture90"), env.user.id))
    login = client.post("/api/users/login", json={"telNum": "13900000061", "password": "fixture90"})
    assert login.status_code == 200, login.text
    client.headers["Authorization"] = f"Bearer {login.json()['data']['token']}"
    assert client.get(pending_url).status_code == 401
    assert client.get(path).status_code == 404
    assert client.post(f"{path}/download").status_code == 404
    assert client.get(VECTOR_URL, params=payload).status_code == 404


@pytest.mark.postgres
def test_corrupt_product_of_same_size_requires_regeneration(inference_env):
    from services.exports import artifacts

    env = inference_env
    payload = vector_request("identification", seed_legacy_result(env, status="SUCCEEDED"))
    item = process_export(env, payload)
    assert item["status"] == "ready"
    product = artifacts.product(item["id"], "gpkg")
    expected = product.stat()
    with product.open("r+b") as stream:
        stream.seek(0)
        stream.write(b"Broken GeoPackage")
    os.utime(product, ns=(expected.st_atime_ns, expected.st_mtime_ns))
    assert product.stat().st_size == expected.st_size
    assert env.client.post(f"/api/exports/{item['id']}/download").status_code == 409
    assert env.client.get(VECTOR_URL, params=payload).json()["data"]["status"] == "unavailable"
    retried = process_export(env, payload)
    assert retried["status"] == "ready" and retried["id"] != item["id"]


@pytest.mark.postgres
def test_updated_result_version_supersedes_the_old_queued_export(inference_env):

    env = inference_env
    result_id = seed_legacy_result(env, status="SUCCEEDED")
    payload = vector_request("identification", result_id)
    first = env.client.post(VECTOR_URL, json=payload)
    assert first.status_code == 202
    old_export = first.json()["data"]["id"]
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE classification_results SET completed_at=now() WHERE id=%s", (result_id,))
    assert env.client.get(VECTOR_URL, params=payload).json()["data"]["status"] == "unavailable"
    ready = process_export(env, payload)
    assert ready["id"] != old_export and ready["status"] == "ready"
    assert env.client.get(f"/api/exports/{old_export}").json()["data"]["status"] == "unavailable"
    assert env.client.post(f"/api/exports/{old_export}/download").status_code == 409


@pytest.mark.postgres
def test_expiry_refuses_new_downloads_but_protects_an_open_stream(inference_env, monkeypatch):
    from router.exports.routes import _LeasedDownload
    from services.exports import artifacts

    env = inference_env
    payload = vector_request("identification", seed_legacy_result(env, status="SUCCEEDED"))
    item = process_export(env, payload)
    assert item["status"] == "ready"
    export_id = item["id"]
    path = f"/api/exports/{export_id}"
    grant = env.client.post(f"{path}/download").json()["data"]["url"]
    began, continue_download = Event(), Event()
    response_call = _LeasedDownload.__call__

    async def pause_download(self, scope, receive, send):
        async def pause_body(message):
            if message["type"] == "http.response.start":
                began.set()
                assert await asyncio.to_thread(continue_download.wait, 10)
            await send(message)

        await response_call(self, scope, receive, pause_body)

    monkeypatch.setattr(_LeasedDownload, "__call__", pause_download)
    lifecycle = env.client.app.state.vector_exports
    product = artifacts.product(export_id, "gpkg")
    with ThreadPoolExecutor(1) as thread:
        response = thread.submit(env.client.get, grant)
        try:
            assert began.wait(10)
            with env.connection.cursor() as cursor:
                cursor.execute("UPDATE vector_exports SET expires_at=now() WHERE id=%s", (export_id,))
            assert env.client.get(path).json()["data"]["status"] == "expired"
            assert env.client.post(f"{path}/download").status_code == 409
            env.client.portal.call(lifecycle.cleanup_once)
            assert product.exists()
        finally:
            continue_download.set()
        assert response.result(timeout=10).status_code == 200
    env.client.portal.call(lifecycle.cleanup_once)
    assert not product.exists()
    assert process_export(env, payload)["id"] != export_id
