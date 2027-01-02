import asyncio
import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from io import BytesIO
from threading import Event
from zipfile import ZipFile

from fastapi.testclient import TestClient
import pytest

from tests.support.comparison_workflow import (
    comparison_env as comparison_fixture,
    submit_and_complete_comparison as _complete_comparison,
)


URL = "/api/exports/change-zip"
FILES = {"transition.tif", "visualization.png", "legend.json"}
comparison_env = comparison_fixture


def _messages(client):
    return [item for item in client.get("/api/notifications").json()["data"]["items"]
            if item["operation_type"] == "change_zip"]


def test_change_zip_write_requires_authentication():
    from main import app

    response = TestClient(app).post(URL, json={"result_id": "1"})
    assert response.status_code == 401, response.text


@pytest.mark.postgres
def test_two_requests_share_a_queued_zip_and_download_only_the_saved_files(comparison_env):
    env = comparison_env
    client = env.client
    _, result_id = _complete_comparison(env)
    requested = {"result_id": str(result_id)}
    assert client.get(URL, params=requested).json()["data"] is None
    first = client.post(URL, json=requested)
    assert first.status_code == 202, first.text
    item = first.json()["data"]
    assert (item["status"], item["progress"], item["created"]) == ("queued", 0, True)
    second = client.post(URL, json=requested)
    assert second.status_code == 200, second.text
    assert second.json()["data"] == {**item, "created": False}
    (task,) = client.get("/api/tasks?kind=change_zip&status=active").json()["data"]["items"]
    assert task["status"] == "QUEUED"
    assert task["target"]["result_id"] == str(result_id)

    download_path = f"{URL}/{item['id']}/download"
    assert client.post(download_path).status_code == 409
    assert client.portal.call(client.app.state.change_zip.process_next)
    ready = client.get(URL, params=requested).json()["data"]
    assert (ready["id"], ready["status"], ready["progress"]) == (item["id"], "ready", 100)
    detail = client.get(f"/api/tasks/{task['id']}").json()["data"]
    assert detail["zip_item"] == ready
    (message,) = _messages(client)
    assert message["outcome"] == "success"
    target = client.post(f"/api/notifications/{message['id']}/open").json()["data"]["target"]
    assert target["task_id"] == task["id"]
    grant = client.post(download_path)
    assert grant.status_code == 200, grant.text
    received = client.get(grant.json()["data"]["url"])
    assert received.status_code == 200, received.text
    with ZipFile(BytesIO(received.content)) as archive:
        assert set(archive.namelist()) == FILES
        for filename in FILES:
            assert archive.read(filename) == (env.root / "artifacts" / str(result_id) / filename).read_bytes()


@pytest.mark.postgres
def test_restart_recovers_validated_zip_without_repacking_or_extending_its_lifetime(comparison_env, monkeypatch):
    from services.exports import change_zip_artifacts, change_zip_lifecycle

    env = comparison_env
    client = env.client
    _, result_id = _complete_comparison(env)
    item = client.post(URL, json={"result_id": str(result_id)}).json()["data"]
    path = f"{URL}/{item['id']}"
    product = change_zip_artifacts.product(item["id"])

    async def prevent_commit(db, export, now):
        assert export.status == "ready"
        raise RuntimeError("interruption after validated ZIP publication")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(change_zip_lifecycle, "record_zip_outcome", prevent_commit)
        with pytest.raises(RuntimeError, match="interruption after validated ZIP publication"):
            client.portal.call(client.app.state.change_zip.process_next)
    running = client.get(path).json()["data"]
    assert (running["status"], running["progress"]) == ("running", 99)
    assert client.post(f"{path}/download").status_code == 409
    assert not _messages(client)
    completed = json.loads((product.parent / "receipt.json").read_text(encoding="utf-8"))["generated_at"]
    previous_mtime = product.stat().st_mtime_ns
    residue = product.parent / ".staging-interrupted"
    residue.mkdir()
    (residue / "result.zip").write_bytes(b"incomplete")

    restarted = change_zip_lifecycle.ChangeZipLifecycle(env.sessions)
    client.portal.call(restarted.recover)
    assert client.portal.call(restarted.process_next)
    assert not client.portal.call(restarted.process_next)
    ready = client.get(path).json()["data"]
    assert (ready["status"], ready["progress"]) == ("ready", 100)
    assert datetime.fromisoformat(ready["expires_at"]) == datetime.fromisoformat(completed) + timedelta(hours=24)
    assert product.stat().st_mtime_ns == previous_mtime
    assert not residue.exists()
    assert [message["outcome"] for message in _messages(client)] == ["success"]


@pytest.mark.postgres
def test_restart_replaces_an_incomplete_staging_file(comparison_env):
    from services.exports import change_zip_artifacts, change_zip_lifecycle

    env = comparison_env
    client = env.client
    _, result_id = _complete_comparison(env)
    item = client.post(URL, json={"result_id": str(result_id)}).json()["data"]
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE change_zip_exports SET status='running', progress=32 WHERE id=%s", (item["id"],))
    product = change_zip_artifacts.product(item["id"])
    partial = product.parent / ".staging-interrupted" / "result.zip"
    partial.parent.mkdir(parents=True)
    partial.write_bytes(b"truncated archive")
    assert client.post(f"{URL}/{item['id']}/download").status_code == 409
    lifecycle = change_zip_lifecycle.ChangeZipLifecycle(env.sessions)
    client.portal.call(lifecycle.recover)
    assert client.portal.call(lifecycle.process_next)
    assert not partial.exists()
    with ZipFile(product) as archive:
        assert set(archive.namelist()) == FILES
    assert [message["outcome"] for message in _messages(client)] == ["success"]


@pytest.mark.postgres
def test_expiry_refuses_new_streams_and_keeps_zip_until_two_existing_streams_end(comparison_env, monkeypatch):
    from router.exports.responses import LeasedDownload
    from services.exports.change_zip_artifacts import product
    from services.image import storage

    env = comparison_env
    client = env.client
    _, result_id = _complete_comparison(env)
    requested = {"result_id": str(result_id)}
    export_id = client.post(URL, json=requested).json()["data"]["id"]
    path = f"{URL}/{export_id}"
    lifecycle = client.app.state.change_zip
    assert client.portal.call(lifecycle.process_next)
    monkeypatch.setattr(storage, "IMAGE_DIR", env.root)
    grants = [client.post(f"{path}/download").json()["data"]["url"] for _ in range(3)]
    streams = {grant: (Event(), Event()) for grant in grants[:2]}
    original = LeasedDownload.__call__

    async def pause_registered_download(self, scope, receive, send):
        began, resume = streams[scope["path"]]

        async def observe(message):
            if message["type"] == "http.response.start":
                began.set()
                assert await asyncio.to_thread(resume.wait, 10)
            await send(message)

        await original(self, scope, receive, observe)

    monkeypatch.setattr(LeasedDownload, "__call__", pause_registered_download)
    with ThreadPoolExecutor(2) as threads:
        responses = [threads.submit(client.get, grant) for grant in grants[:2]]
        try:
            assert all(began.wait(10) for began, _ in streams.values())
            blocked = client.delete("/api/users/deleteUser")
            assert blocked.status_code == 409
            assert [(item["kind"], item["count"]) for item in blocked.json()["data"]["blockers"]] == [("download_transfer", 2)]
            with env.connection.cursor() as cursor:
                cursor.execute("UPDATE change_zip_exports SET expires_at=now() WHERE id=%s", (export_id,))
            assert client.get(URL, params=requested).json()["data"]["status"] == "expired"
            assert client.post(f"{path}/download").status_code == 410
            assert client.get(grants[2]).status_code == 410
            client.portal.call(lifecycle.cleanup_once)
            assert product(export_id).exists()
            streams[grants[0]][1].set()
            assert responses[0].result(timeout=10).status_code == 200
            client.portal.call(lifecycle.cleanup_once)
            assert product(export_id).exists()
        finally:
            for _, resume in streams.values():
                resume.set()
        assert responses[1].result(timeout=10).content == responses[0].result().content
    client.portal.call(lifecycle.cleanup_once)
    assert not product(export_id).exists()
    assert not client.portal.call(lifecycle.process_next)
    assert len(_messages(client)) == 1
    restarted = client.post(URL, json=requested)
    assert restarted.status_code == 202 and restarted.json()["data"]["id"] != export_id
    assert client.portal.call(lifecycle.process_next)
    assert [message["outcome"] for message in _messages(client)] == ["success", "success"]
    from tests.support.accounts import confirm_account_closure

    assert confirm_account_closure(client).status_code == 200


@pytest.mark.postgres
def test_direct_artifact_transfer_points_to_its_current_personal_task(comparison_env, monkeypatch):
    from router.resource.responses import ResultDownload

    client = comparison_env.client
    _, result_id = _complete_comparison(comparison_env)
    (task,) = client.get("/api/tasks?kind=classification_change").json()["data"]["items"]
    started, resume = Event(), Event()
    send_file = ResultDownload.__call__

    async def wait_in_transfer(self, scope, receive, send):
        async def observe(message):
            if message["type"] == "http.response.start":
                started.set()
                assert await asyncio.to_thread(resume.wait, 10)
            await send(message)

        await send_file(self, scope, receive, observe)

    monkeypatch.setattr(ResultDownload, "__call__", wait_in_transfer)
    with ThreadPoolExecutor() as threads:
        transferring = threads.submit(client.get, f"/api/change-results/history/{result_id}/artifacts/visualization.png")
        try:
            assert started.wait(10)
            preview = client.get("/api/users/deleteUser")
            (blocker,) = preview.json()["data"]["blockers"]
            assert blocker == {"kind": "download_transfer", "count": 1,
                               "targets": [{"type": "task", "id": str(task["id"])}]}
        finally:
            resume.set()
        assert transferring.result(timeout=10).status_code == 200
    assert client.get("/api/users/deleteUser").json()["data"]["blockers"] == []


@pytest.mark.postgres
def test_deletion_preview_rechecks_zip_work_and_deleted_messages_cannot_open_it(comparison_env):
    env = comparison_env
    client = env.client
    comparison, result_id = _complete_comparison(env)
    history = "/api/change-results/history"
    preview = client.post(f"{history}/delete-preview", json={"result_ids": [result_id]}).json()["data"]
    requested = {"result_id": str(result_id)}
    export_id = client.post(URL, json=requested).json()["data"]["id"]
    stale = client.post(f"{history}/delete-confirm", json={"confirmation_token": preview["confirmation_token"]})
    assert stale.status_code == 409 and stale.json()["data"]["error_code"] == "HISTORY_DELETE_PREVIEW_CHANGED"
    preview = client.post(f"{history}/delete-preview", json={"result_ids": [result_id]}).json()["data"]
    assert (preview["change_zips_to_delete"], preview["change_zips_to_stop"]) == (0, 1)
    confirmed = client.post(f"{history}/delete-confirm", json={"confirmation_token": preview["confirmation_token"]})
    assert confirmed.status_code == 200, confirmed.text
    assert not client.portal.call(client.app.state.change_zip.process_next)
    assert client.get(URL, params=requested).status_code == 404
    assert client.get(f"/api/change-results/{comparison['request_id']}/download.zip").status_code == 404
    assert client.post(f"{URL}/{export_id}/download").status_code == 404
    (message,) = _messages(client)
    assert message["outcome"] == "cancelled"
    target = client.post(f"/api/notifications/{message['id']}/open").json()["data"]["target"]
    assert target["status"] == "deleted"


@pytest.mark.postgres
def test_a_zip_completed_after_deletion_preview_requires_fresh_confirmation(comparison_env):
    env = comparison_env
    client = env.client
    _, result_id = _complete_comparison(env)
    export = client.post(URL, json={"result_id": str(result_id)}).json()["data"]
    history = "/api/change-results/history"
    payload = {"result_ids": [result_id]}
    pending = client.post(f"{history}/delete-preview", json=payload).json()["data"]
    assert (pending["change_zips_to_delete"], pending["change_zips_to_stop"]) == (0, 1)
    assert client.portal.call(client.app.state.change_zip.process_next)
    stale = client.post(f"{history}/delete-confirm", json={"confirmation_token": pending["confirmation_token"]})
    assert stale.status_code == 409 and stale.json()["data"]["error_code"] == "HISTORY_DELETE_PREVIEW_CHANGED"
    assert client.post(f"{URL}/{export['id']}/download").status_code == 200
    ready = client.post(f"{history}/delete-preview", json=payload).json()["data"]
    assert (ready["change_zips_to_delete"], ready["change_zips_to_stop"]) == (1, 0)
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE change_zip_exports SET expires_at=now() WHERE id=%s", (export["id"],))
    client.portal.call(client.app.state.change_zip.cleanup_once)
    expired = client.post(f"{history}/delete-confirm", json={"confirmation_token": ready["confirmation_token"]})
    assert expired.status_code == 409
    fresh = expired.json()["data"]["preview"]
    assert fresh["change_zips_to_delete"] == 0
    confirmed = client.post(f"{history}/delete-confirm", json={"confirmation_token": fresh["confirmation_token"]})
    assert confirmed.status_code == 200, confirmed.text


@pytest.mark.postgres
@pytest.mark.parametrize("first", ["submission", "closure"])
def test_zip_admission_and_account_closure_share_the_owner_lock(comparison_env, monkeypatch, first):
    from sqlalchemy import text

    from crud.accounts.users import get_user_by_id
    from services.accounts.account_closure import close_account
    from services.exports import change_zip_requests
    from services.image import storage
    from tests.support.inference import switch_owner, wait_for_blocked_request

    env = comparison_env
    client = env.client
    _, result_id = _complete_comparison(env)
    requested = {"result_id": str(result_id)}
    owner_id = env.user.id
    monkeypatch.setattr(storage, "IMAGE_DIR", env.root)
    if first == "submission":
        accepted, release = Event(), Event()
        accept_task = change_zip_requests.accept_task
        lock_owner = None

        async def hold_acceptance(db, **kwargs):
            nonlocal lock_owner
            attempt = await accept_task(db, **kwargs)
            lock_owner = await db.scalar(text("SELECT pg_backend_pid()"))
            accepted.set()
            assert await asyncio.to_thread(release.wait, 10)
            return attempt

        monkeypatch.setattr(change_zip_requests, "accept_task", hold_acceptance)
        with ThreadPoolExecutor(2) as threads:
            submitting = threads.submit(client.post, URL, json=requested)
            try:
                assert accepted.wait(10)
                closing = threads.submit(client.delete, "/api/users/deleteUser")
                wait_for_blocked_request(env, lock_owner, closing)
            finally:
                release.set()
            assert submitting.result(timeout=10).status_code == 202
            blocked = closing.result(timeout=10)
        assert blocked.status_code == 409 and "分类对比 ZIP" in blocked.json()["message"]
    else:
        from tests.support.accounts import account_closure_confirmation

        confirmation = account_closure_confirmation(client)["confirmation_token"]

        async def close_before_submission(threads):
            async with env.sessions() as db:
                await get_user_by_id(db, owner_id, lock=True)
                lock_owner = await db.scalar(text("SELECT pg_backend_pid()"))
                submitting = threads.submit(client.post, URL, json=requested)
                await asyncio.to_thread(wait_for_blocked_request, env, lock_owner, submitting)
                assert (await close_account(db, owner_id, env.user.token_version, confirmation))["id"] == owner_id
                return submitting

        with ThreadPoolExecutor(1) as threads:
            rejected = asyncio.run(close_before_submission(threads)).result(timeout=10)
        assert rejected.status_code == 401, rejected.text
        assert not client.portal.call(client.app.state.change_zip.process_next)
    switch_owner(env)
    assert client.get(URL, params=requested).status_code == 404
    assert client.get("/api/tasks?kind=change_zip").json()["data"]["total"] == 0
