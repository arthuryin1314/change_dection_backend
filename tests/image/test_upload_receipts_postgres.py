import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import md5, sha256
import os
from threading import Event
from time import monotonic, sleep, time
from uuid import uuid4

import numpy as np
import pytest
from sqlalchemy import text

from config.db_config import get_db
from schemas.image.upload_id import parse_upload_id
from services.image import lifecycle, map_publications, storage, upload_receipts, upload_sessions
from services.resource import cleanup, recovery
from tests.support.accounts import LEGACY_PASSWORD, VERIFIED_PHONE, authorization, confirm_account_closure, login
from tests.support.postgres import POSTGRES_MARKS
from tests.support.rasters import write_raster
from utils.gis.geoserver import GeoServerRequestError


pytestmark = POSTGRES_MARKS
UPLOADS = "/api/images/uploads"


@pytest.fixture
def uploads(account_database, monkeypatch, tmp_path):
    client = account_database[0]
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")
    owner = authorization(login(client, VERIFIED_PHONE))
    other = authorization(login(client, "13900000072", LEGACY_PASSWORD))
    return client, owner, other


def _payload(data, *, upload_id=None, chunk_size=4):
    return {
        "uploadId": upload_id or uuid4().hex,
        "fileName": "river.tif",
        "fileSize": len(data),
        "chunkSize": chunk_size,
        "totalChunks": (len(data) + chunk_size - 1) // chunk_size,
        "fileHash": md5(data).hexdigest(),
        "hashAlgorithm": "md5",
        "purpose": "create",
    }


@pytest.fixture
def raster(tmp_path, monkeypatch):
    path = write_raster(tmp_path / "river.tif", np.ones((3, 16, 16), dtype=np.uint8), crs="EPSG:32651")
    monkeypatch.setattr(storage, "IMAGE_DIR", tmp_path / "published")
    monkeypatch.setattr(cleanup, "OPERATION_DIR", tmp_path / "operations")

    async def publish(_path, layer_name):
        return f"https://example.test/wms/{layer_name}"

    async def remove(_layer_name):
        pass

    monkeypatch.setattr(map_publications, "publish_geotiff_layer", publish)
    monkeypatch.setattr(cleanup, "delete_geotiff_layer", remove)
    return path.read_bytes()


def _upload_all(client, owner, payload, data):
    started = client.post(UPLOADS, json=payload, headers=owner)
    assert started.status_code == 200, started.text
    endpoint = f"{UPLOADS}/{payload['uploadId']}"
    for index, start in enumerate(range(0, len(data), payload["chunkSize"])):
        part = client.put(f"{endpoint}/chunks/{index}", headers=owner, files={
            "chunk": ("part", data[start:start + payload["chunkSize"]]),
        })
        assert part.status_code == 200, part.text
    assert client.get(endpoint, headers=owner).json()["data"]["status"] == "awaiting_confirmation"
    return endpoint


def _image_form(upload_id, name="新增河流影像"):
    return {"uploadId": upload_id, "imageName": name, "captureDate": "2025-12-03", "resolution": "10"}


def _wait_for(check):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        if result := check():
            return result
        sleep(0.025)
    pytest.fail("等待地图发布或清理超时")


def _ready_image(client, owner, image_id):
    def ready():
        image = client.get(f"/api/images/{image_id}", headers=owner).json()["data"]
        return image if image["map_status"] == "ready" else None

    return _wait_for(ready)


def _map_messages(client, owner):
    response = client.get("/api/notifications", headers=owner)
    assert response.status_code == 200, response.text
    return [item for item in response.json()["data"]["items"] if item["operation_type"] == "image_map_publication"]


@pytest.mark.parametrize("operation", ["replace", "delete"])
def test_logout_rejects_original_file_write_already_waiting_for_image_lock(uploads, raster, account_database, operation):
    client, owner, _ = uploads
    sessions = account_database[-1]
    created = _payload(raster, chunk_size=512)
    _upload_all(client, owner, created, raster)
    image = client.post("/api/images", headers=owner, data=_image_form(created["uploadId"])).json()["data"]
    image_id = image["id"]
    image_url = f"/api/images/{image_id}"
    _ready_image(client, owner, image_id)
    if operation == "replace":
        replacement = {**_payload(raster, chunk_size=512), "purpose": "replace", "targetImageId": image_id,
                       "targetImageVersion": image["image_version"]}
        receipt_url = _upload_all(client, owner, replacement, raster)
        method, url, params = "PUT", image_url, {"data": {"uploadId": replacement["uploadId"]}}
    else:
        method, url, params = "DELETE", f"/api/images/delete/{image_id}", {"params": {"image_version": image["image_version"]}}

    async def logout_before_releasing_image():
        async with sessions() as locker, sessions() as observer:
            blocker_pid = await locker.scalar(text("SELECT pg_backend_pid()"))
            assert await locker.scalar(text("SELECT id FROM images WHERE id = :image_id FOR UPDATE"), {"image_id": image_id}) == image_id
            with ThreadPoolExecutor() as pool:
                pending = asyncio.wrap_future(pool.submit(client.request, method, url, headers=owner, **params))
                try:
                    async with asyncio.timeout(5):
                        while not await observer.scalar(text(
                            "SELECT EXISTS (SELECT 1 FROM pg_locks WHERE NOT granted "
                            "AND :pid = ANY(pg_blocking_pids(pid)))"
                        ), {"pid": blocker_pid}):
                            assert not pending.done(), "原图请求应已完成认证并等待影像锁"
                            await asyncio.sleep(0.02)
                        logout = await asyncio.to_thread(client.post, "/api/users/logout", headers=owner)
                        assert logout.status_code == 200, logout.text
                finally:
                    await locker.rollback()
                return await asyncio.wait_for(pending, timeout=5)

    rejected = asyncio.run(logout_before_releasing_image())
    assert rejected.status_code == 401, rejected.text
    renewed = authorization(login(client, VERIFIED_PHONE))
    current = client.get(image_url, headers=renewed)
    assert current.status_code == 200, current.text
    assert current.json()["data"]["image_version"] == image["image_version"]
    if operation == "replace":
        assert client.get(receipt_url, headers=renewed).json()["data"]["status"] == "awaiting_confirmation"


def test_logout_during_tiff_staging_leaves_original_and_replacement_receipt_unchanged(uploads, raster, monkeypatch):
    client, owner, _ = uploads
    source = _payload(raster, chunk_size=512)
    _upload_all(client, owner, source, raster)
    image = client.post("/api/images", headers=owner, data=_image_form(source["uploadId"])).json()["data"]
    image_url = f"/api/images/{image['id']}"
    _ready_image(client, owner, image["id"])
    replacement = {**_payload(raster, chunk_size=512), "purpose": "replace", "targetImageId": image["id"],
                   "targetImageVersion": image["image_version"]}
    receipt_url = _upload_all(client, owner, replacement, raster)
    staged, release = Event(), Event()
    merge = lifecycle._merge_tif

    def wait_after_staging(*args):
        result = merge(*args)
        staged.set()
        assert release.wait(10)
        return result

    monkeypatch.setattr(lifecycle, "_merge_tif", wait_after_staging)
    with ThreadPoolExecutor() as pool:
        pending = pool.submit(client.put, image_url, headers=owner, data={"uploadId": replacement["uploadId"]})
        try:
            assert staged.wait(5)
            assert len(list(storage.IMAGE_DIR.glob("*.tif"))) == 2
            logout = client.post("/api/users/logout", headers=owner)
            assert logout.status_code == 200, logout.text
        finally:
            release.set()
        rejected = pending.result(timeout=5)
    assert rejected.status_code == 401, rejected.text
    renewed = authorization(login(client, VERIFIED_PHONE))
    assert client.get(image_url, headers=renewed).json()["data"]["image_version"] == image["image_version"]
    assert client.get(receipt_url, headers=renewed).json()["data"]["status"] == "awaiting_confirmation"
    assert [path.name for path in storage.IMAGE_DIR.glob("*.tif")] == [image["img_path"]]


def test_replacing_an_image_retires_other_uploads_bound_to_its_old_version(uploads, raster):
    client, owner, other = uploads
    created = _payload(raster, chunk_size=512)
    _upload_all(client, owner, created, raster)
    image = client.post("/api/images", headers=owner, data=_image_form(created["uploadId"])).json()["data"]
    path = f"/api/images/{image['id']}"
    preview = client.get(f"{path}/mutation-preview", headers=owner)
    assert preview.status_code == 200, preview.text
    expected = preview.json()["data"]
    assert expected == {"image_id": image["id"], "image_version": image["image_version"], "references": []}
    assert client.get(f"{path}/mutation-preview", headers=other).status_code == 404

    files = [{**_payload(raster, chunk_size=512), "purpose": "replace", "targetImageId": image["id"],
              "targetImageVersion": image["image_version"]} for _ in range(3)]
    winner, paused, unfinished = files
    winner_path = _upload_all(client, owner, winner, raster)
    paused_path = _upload_all(client, owner, paused, raster)
    assert client.post(f"{paused_path}/pause", headers=owner).json()["data"]["status"] == "paused"
    assert client.post(UPLOADS, json=unfinished, headers=owner).status_code == 200
    unfinished_path = f"{UPLOADS}/{unfinished['uploadId']}"
    assert client.put(f"{unfinished_path}/chunks/0", headers=owner, files={"chunk": ("part", raster[:512])}).status_code == 200
    result = client.put(path, headers=owner, data={"uploadId": winner["uploadId"]})
    assert result.status_code == 200, result.text
    assert result.json()["data"]["image_version"] != image["image_version"]
    assert client.get(winner_path, headers=owner).json()["data"]["resultState"] == "current"

    for payload, endpoint in ((paused, paused_path), (unfinished, unfinished_path)):
        assert client.get(endpoint, headers=other).status_code == 404
        assert client.get(endpoint, headers=owner).json()["data"]["status"] == "expired"
        assert client.post(f"{endpoint}/resume", headers=owner).json()["data"]["status"] == "expired"
        assert client.post(UPLOADS, headers=owner, json=payload).json()["data"]["status"] == "expired"
        for delayed in (client.put(path, headers=owner, data={"uploadId": payload["uploadId"]}),
                        client.put(f"{endpoint}/chunks/0", headers=owner, files={"chunk": ("part", raster[:512])})):
            assert delayed.status_code == 409, delayed.text
            assert delayed.json()["data"]["status"] == "expired"
    stale = client.delete(f"/api/images/delete/{image['id']}", headers=owner,
                          params={"image_version": image["image_version"]})
    assert stale.status_code == 409, stale.text
    assert stale.json()["data"]["error_code"] == "IMAGE_VERSION_CHANGED"


def test_deletion_retires_an_inflight_replacement_part(uploads, raster, monkeypatch):
    client, owner, _ = uploads
    source = _payload(raster, chunk_size=512)
    _upload_all(client, owner, source, raster)
    image = client.post("/api/images", headers=owner, data=_image_form(source["uploadId"])).json()["data"]
    replacement = {**_payload(raster, chunk_size=512), "purpose": "replace", "targetImageId": image["id"],
                   "targetImageVersion": image["image_version"]}
    assert client.post(UPLOADS, json=replacement, headers=owner).status_code == 200
    endpoint = f"{UPLOADS}/{replacement['uploadId']}"
    entered, release = Event(), Event()
    save = upload_sessions.save_upload_chunk

    def receive_part(*args, **kwargs):
        entered.set()
        assert release.wait(10)
        return save(*args, **kwargs)

    monkeypatch.setattr(upload_sessions, "save_upload_chunk", receive_part)
    with ThreadPoolExecutor() as pool:
        landing = pool.submit(client.put, f"{endpoint}/chunks/0", headers=owner, files={"chunk": ("part", raster[:512])})
        try:
            assert entered.wait(5)
            deleted = client.delete(f"/api/images/delete/{image['id']}", headers=owner,
                                    params={"image_version": image["image_version"]})
            assert deleted.status_code == 200, deleted.text
        finally:
            release.set()
        late_response = landing.result(timeout=5)
    assert late_response.status_code == 200, late_response.text
    assert late_response.json()["data"]["status"] == "expired"
    assert not list(upload_sessions.TMP_UPLOAD_DIR.rglob("*.part"))


@pytest.mark.parametrize("operation", ["replace", "delete"])
def test_concurrent_cancel_does_not_overwrite_expired_replacement_receipt(uploads, raster, monkeypatch, operation):
    client, owner, _ = uploads
    created = _payload(raster, chunk_size=512)
    _upload_all(client, owner, created, raster)
    image = client.post("/api/images", headers=owner, data=_image_form(created["uploadId"])).json()["data"]
    image_id = image["id"]
    _ready_image(client, owner, image_id)
    replacement = {**_payload(raster, chunk_size=512), "purpose": "replace", "targetImageId": image_id,
                   "targetImageVersion": image["image_version"]}
    cancel_url = _upload_all(client, owner, replacement, raster)
    if operation == "replace":
        winner = {**replacement, "uploadId": uuid4().hex}
        _upload_all(client, owner, winner, raster)
    inspected, release = Event(), Event()
    inspect = upload_receipts.inspect

    async def hold_cancellation(db, receipt):
        current = await inspect(db, receipt)
        if receipt.upload_id == replacement["uploadId"] and current["status"] == "awaiting_confirmation":
            inspected.set()
            assert await asyncio.to_thread(release.wait, 10)
        return current

    monkeypatch.setattr(upload_receipts, "inspect", hold_cancellation)
    with ThreadPoolExecutor() as pool:
        cancelling = pool.submit(client.delete, cancel_url, headers=owner)
        try:
            assert inspected.wait(5)
            if operation == "replace":
                changed = client.put(f"/api/images/{image_id}", headers=owner, data={"uploadId": winner["uploadId"]})
            else:
                changed = client.delete(f"/api/images/delete/{image_id}", headers=owner,
                                        params={"image_version": image["image_version"]})
            assert changed.status_code == 200, changed.text
        finally:
            release.set()
        cancelled = cancelling.result(timeout=5)
    assert cancelled.status_code == 200, cancelled.text
    assert cancelled.json()["data"]["status"] == "expired"
    assert client.get(cancel_url, headers=owner).json()["data"]["status"] == "expired"


def test_receipt_counts_confirmed_bytes_once_including_the_short_last_part(uploads):
    client, owner, _ = uploads
    payload = _payload(b"abcdef")
    start = client.post(UPLOADS, headers=owner, json=payload).json()["data"]
    endpoint = f"{UPLOADS}/{payload['uploadId']}"
    assert start["uploadedBytes"] == 0
    assert start["fileSize"] == 6
    expires = datetime.fromisoformat(start["expiresAt"])
    assert expires.tzinfo == timezone.utc
    assert 86_390 <= (expires - datetime.now(timezone.utc)).total_seconds() <= 86_400

    for index, part, confirmed in [(1, b"ef", 2), (1, b"ef", 2), (0, b"abcd", 6)]:
        result = client.put(f"{endpoint}/chunks/{index}", headers=owner, files={"chunk": ("part", part)})
        assert result.status_code == 200, result.text
        snapshot = result.json()["data"]
        assert snapshot["uploadedBytes"] == confirmed
        assert snapshot["fileSize"] == 6
        assert client.get(endpoint, headers=owner).json()["data"] == snapshot
    assert snapshot["status"] == "awaiting_confirmation"
    assert snapshot["uploadedChunks"] == [0, 1]


def test_pause_blocks_other_tabs_from_receiving_or_saving_until_explicit_resume(uploads):
    client, owner, _ = uploads
    payload = _payload(b"abcdefghij", chunk_size=6)
    upload_id = payload["uploadId"]
    endpoint = f"{UPLOADS}/{upload_id}"
    assert client.post(UPLOADS, headers=owner, json=payload).status_code == 200
    first = client.put(f"{endpoint}/chunks/0", headers=owner, files={"chunk": ("part", b"abcdef")})
    assert first.status_code == 200, first.text
    active = first.json()["data"]
    assert active["uploadedBytes"] == 6

    paused = client.post(f"{endpoint}/pause", headers=owner)
    assert paused.status_code == 200, paused.text
    assert paused.json()["data"] == {**active, "status": "paused"}
    assert client.get(endpoint, headers=owner).json()["data"] == paused.json()["data"]
    assert client.post(UPLOADS, headers=owner, json=payload).json()["data"] == paused.json()["data"]
    for blocked in (
        client.put(f"{endpoint}/chunks/1", headers=owner, files={"chunk": ("part", b"ghij")}),
        client.post("/api/images", headers=owner, data=_image_form(upload_id)),
    ):
        assert blocked.status_code == 409, blocked.text
        assert blocked.json()["data"]["status"] == "paused"

    resumed = client.post(f"{endpoint}/resume", headers=owner)
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()["data"] == active
    last = client.put(f"{endpoint}/chunks/1", headers=owner, files={"chunk": ("part", b"ghij")})
    assert last.status_code == 200, last.text
    ready = last.json()["data"]
    assert ready["uploadedBytes"] == 10
    assert ready["status"] == "awaiting_confirmation"
    assert client.post(f"{endpoint}/pause", headers=owner).json()["data"] == {**ready, "status": "paused"}
    assert client.post(f"{endpoint}/resume", headers=owner).json()["data"] == ready


def test_cancel_removes_only_its_paused_session_and_retains_the_cancelled_receipt(uploads):
    client, owner, _ = uploads
    first, second = (_payload(b"abcdefghij", chunk_size=6) for _ in range(2))
    endpoint, independent = (f"{UPLOADS}/{payload['uploadId']}" for payload in (first, second))
    for payload, path in ((first, endpoint), (second, independent)):
        assert client.post(UPLOADS, headers=owner, json=payload).status_code == 200
        part = client.put(f"{path}/chunks/0", headers=owner, files={"chunk": ("part", b"abcdef")})
        assert part.status_code == 200, part.text
    assert client.post(f"{endpoint}/pause", headers=owner).json()["data"]["status"] == "paused"
    assert len(list(upload_sessions.TMP_UPLOAD_DIR.glob("*"))) == 2

    cancelled = client.delete(endpoint, headers=owner)
    assert cancelled.status_code == 200, cancelled.text
    receipt = cancelled.json()["data"]
    assert receipt["status"] == "cancelled"
    assert receipt["resultImageId"] is None
    assert (receipt["uploadedBytes"], receipt["fileSize"], receipt["expiresAt"]) == (0, 10, None)
    assert len(list(upload_sessions.TMP_UPLOAD_DIR.glob("*"))) == 1
    assert [part.read_bytes() for part in upload_sessions.TMP_UPLOAD_DIR.rglob("*.part")] == [b"abcdef"]
    assert client.get(independent, headers=owner).json()["data"]["uploadedBytes"] == 6
    assert client.get(endpoint, headers=owner).json()["data"] == receipt
    assert client.post(f"{endpoint}/resume", headers=owner).json()["data"] == receipt


def test_signed_out_or_other_account_cannot_change_a_paused_upload(uploads):
    client, owner, other = uploads
    payload = _payload(b"abcdefgh")
    endpoint = f"{UPLOADS}/{payload['uploadId']}"
    assert client.post(UPLOADS, headers=owner, json=payload).status_code == 200
    assert client.post(f"{endpoint}/pause", headers=owner).json()["data"]["status"] == "paused"
    assert client.post("/api/users/logout", headers=owner).status_code == 200
    assert client.post(f"{endpoint}/resume", headers=owner).status_code == 401
    assert client.post(f"{endpoint}/resume", headers=other).status_code == 404
    assert client.post(f"{endpoint}/pause", headers=other).status_code == 404
    assert client.delete(endpoint, headers=other).status_code == 404
    next_login = authorization(login(client, VERIFIED_PHONE))
    assert client.get(endpoint, headers=next_login).json()["data"]["status"] == "paused"


def test_upload_number_binds_inputs_and_resumes_only_its_own_parts(uploads):
    client, owner, other = uploads
    payload = _payload(b"abcdefgh")
    upload_id = payload["uploadId"]
    endpoint = f"{UPLOADS}/{upload_id}"

    first = client.post(UPLOADS, json=payload, headers=owner)
    assert first.status_code == 200, first.text
    first_data = first.json()["data"]
    assert first_data.pop("expiresAt")
    assert first_data == {
        "uploadId": upload_id, "uploadedChunks": [], "totalChunks": 2,
        "uploadedBytes": 0, "fileSize": 8,
        "status": "uploading", "purpose": "create", "targetImageId": None,
        "resultImageId": None, "resultContentVersion": None,
    }
    part = client.put(f"{endpoint}/chunks/0", files={"chunk": ("part", b"abcd")}, headers=owner)
    assert part.status_code == 200, part.text
    resumed = client.post(UPLOADS, json=payload, headers=owner)
    assert resumed.json()["data"]["uploadedChunks"] == [0]
    assert client.get(endpoint, headers=owner).json()["data"] == resumed.json()["data"]

    conflict = client.post(UPLOADS, json=_payload(b"abcdefg1", upload_id=upload_id), headers=owner)
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["data"]["error_code"] == "UPLOAD_ID_CONFLICT"
    assert client.get(endpoint, headers=other).status_code == 404
    assert client.delete(endpoint, headers=other).status_code == 404
    assert client.post(UPLOADS, json=payload, headers=other).json()["data"]["uploadedChunks"] == []
    new_number = client.post(UPLOADS, json=_payload(b"abcdefgh"), headers=owner)
    assert new_number.json()["data"]["uploadedChunks"] == []


def test_saved_receipt_survives_staging_cleanup_and_replays_once(uploads, raster, account_database):
    client, owner, _ = uploads
    payload = _payload(raster, chunk_size=512)
    endpoint = _upload_all(client, owner, payload, raster)
    form = _image_form(payload["uploadId"])
    saved = client.post("/api/images", headers=owner, data=form)
    assert saved.status_code == 200, saved.text
    image = saved.json()["data"]
    assert (storage.IMAGE_DIR / image["img_path"]).read_bytes() == raster
    receipt = client.get(endpoint, headers=owner).json()["data"]
    assert receipt["status"] == "saved"
    assert receipt["resultState"] == "current"
    assert receipt["resultImageId"] == image["id"]
    assert receipt["resultContentVersion"] == image["content_version"]
    assert receipt["uploadedChunks"] == []
    assert (receipt["uploadedBytes"], receipt["fileSize"], receipt["expiresAt"]) == (len(raster), len(raster), None)
    assert not list(upload_sessions.TMP_UPLOAD_DIR.rglob("*.part"))

    for meta in upload_sessions.TMP_UPLOAD_DIR.glob("*/session.json"):
        os.utime(meta, (1, 1))
    asyncio.run(upload_sessions.cleanup_expired_tmp_uploads(account_database[-1]))
    assert not list(upload_sessions.TMP_UPLOAD_DIR.glob("*/session.json"))

    assert client.get(endpoint, headers=owner).json()["data"] == receipt
    assert client.delete(endpoint, headers=owner).json()["data"] == receipt
    replay = client.post("/api/images", headers=owner, data={**form, "resolution": "10.0"})
    assert replay.status_code == 200, replay.text
    assert replay.json()["data"]["id"] == image["id"]
    assert replay.json()["data"]["content_version"] == image["content_version"]
    changed = client.post("/api/images", headers=owner, data={**form, "imageName": "其他名称"})
    assert changed.status_code == 409, changed.text
    assert changed.json()["data"]["error_code"] == "UPLOAD_ID_CONFLICT"
    catalog = client.get("/api/images", headers=owner).json()["data"]
    assert [row["id"] for row in catalog["items"] if row["image_name"] == form["imageName"]] == [image["id"]]

    removed = client.delete(f"/api/images/delete/{image['id']}", headers=owner, params={"image_version": image["image_version"]})
    assert removed.status_code == 200, removed.text
    assert client.get(endpoint, headers=owner).json()["data"] == {**receipt, "resultState": "deleted"}
    retry_deleted = client.post("/api/images", headers=owner, data=form)
    assert retry_deleted.status_code == 409, retry_deleted.text
    assert retry_deleted.json()["data"]["error_code"] == "UPLOAD_RESULT_CHANGED"


def test_saved_original_is_available_while_geoserver_is_still_publishing(uploads, raster, monkeypatch):
    client, owner, other = uploads
    payload = _payload(raster, chunk_size=512)
    receipt_url = _upload_all(client, owner, payload, raster)
    entered = Event()
    release = Event()

    async def hold_publication(_path, layer_name):
        entered.set()
        if not await asyncio.to_thread(release.wait, 10):
            raise TimeoutError("测试未释放 GeoServer 发布")
        return f"https://example.test/wms/{layer_name}"

    monkeypatch.setattr(map_publications, "publish_geotiff_layer", hold_publication)
    with ThreadPoolExecutor(max_workers=1) as callers:
        saving = callers.submit(client.post, "/api/images", headers=owner, data=_image_form(payload["uploadId"]))
        try:
            assert entered.wait(10)
            receipt = client.get(receipt_url, headers=owner).json()["data"]
            assert receipt["status"] == "saved"
            image_id = receipt["resultImageId"]
            detail = client.get(f"/api/images/{image_id}", headers=owner).json()["data"]
            assert detail["map_status"] == "publishing"
            assert detail["wms_url"] is None
            assert detail["content_version"] == receipt["resultContentVersion"]
            assert (storage.IMAGE_DIR / detail["img_path"]).read_bytes() == raster
            assert client.get(f"/api/images/{image_id}", headers=other).status_code == 404
            assert saving.result(timeout=1).status_code == 200
        finally:
            release.set()


def test_normal_shutdown_finishes_running_and_queued_map_batches(uploads, raster, monkeypatch):
    client, owner, _ = uploads
    first_running, draining, release = Event(), Event(), Event()
    published = []

    async def publish(path, layer):
        if not first_running.is_set():
            first_running.set()
            if not await asyncio.to_thread(release.wait, 10):
                raise TimeoutError("测试未释放当前发布")
        published.append(path)
        return f"https://example.test/wms/{layer}"

    async def drain():
        draining.set()
        await map_publications.stop()

    monkeypatch.setattr(map_publications, "publish_geotiff_layer", publish)
    image_ids = []
    try:
        for name in ("执行中影像", "排队中影像"):
            payload = _payload(raster, chunk_size=512)
            _upload_all(client, owner, payload, raster)
            response = client.post("/api/images", headers=owner, data=_image_form(payload["uploadId"], name))
            assert response.status_code == 200, response.text
            image_ids.append(response.json()["data"]["id"])
            if len(image_ids) == 1:
                assert first_running.wait(5)
            else:
                assert response.json()["data"]["map_status"] == "pending"
        with ThreadPoolExecutor(max_workers=1) as callers:
            shutdown = callers.submit(client.portal.call, drain)
            try:
                assert draining.wait(5)
                assert not shutdown.done()
            finally:
                release.set()
            shutdown.result(timeout=10)
    finally:
        release.set()

    assert len(published) == 2
    for image_id in image_ids:
        response = client.get(f"/api/images/{image_id}", headers=owner)
        assert response.json()["data"]["map_status"] == "ready"
    assert len(_map_messages(client, owner)) == 2


@pytest.mark.parametrize("retry_succeeds", [True, False])
def test_map_retry_has_one_final_owner_message_and_preserves_original(uploads, raster, monkeypatch, retry_succeeds):
    client, owner, other = uploads
    payload = _payload(raster, chunk_size=512)
    _upload_all(client, owner, payload, raster)
    calls = []
    retry_started = Event()
    release = Event()

    async def publish(path, layer):
        calls.append((path, layer))
        path.with_suffix(".tif.ovr").write_bytes(b"preview-only data")
        if len(calls) == 2:
            retry_started.set()
            if not await asyncio.to_thread(release.wait, 10):
                raise TimeoutError("测试未释放 GeoServer 重试")
            if retry_succeeds:
                return f"https://example.test/wms/{layer}"
        raise GeoServerRequestError("测试地图暂时不可用", status=503)

    monkeypatch.setattr(map_publications, "publish_geotiff_layer", publish)
    saved = client.post("/api/images", headers=owner, data=_image_form(payload["uploadId"]))
    assert saved.status_code == 200, saved.text
    image = saved.json()["data"]
    try:
        assert retry_started.wait(5)
        detail = client.get(f"/api/images/{image['id']}", headers=owner).json()["data"]
        assert detail["map_status"] == "publishing"
        assert detail["wms_url"] is None
        assert _map_messages(client, owner) == []
    finally:
        release.set()

    message, = _wait_for(lambda: _map_messages(client, owner))
    messages_url = f"/api/notifications/{message['id']}/open"
    target = client.post(messages_url, headers=owner).json()["data"]["target"]
    assert target == {"status": "available", "image_id": image["id"], "content_version": image["content_version"]}
    assert client.post(messages_url, headers=other).status_code == 404
    detail = client.get(f"/api/images/{image['id']}", headers=owner).json()["data"]
    assert detail["map_status"] == ("ready" if retry_succeeds else "failed")
    assert bool(detail["map_error"]) is not retry_succeeds
    assert message["outcome"] == ("success" if retry_succeeds else "failed")
    if not retry_succeeds:
        assert message["title"] == "原图已保存，地图预览失败"
        assert detail["wms_url"] is None
    assert len(calls) == 2 and calls[0] == calls[1]
    source, layer = calls[0]
    assert source == storage.IMAGE_DIR / image["img_path"] and source.read_bytes() == raster
    if retry_succeeds:
        assert source.with_suffix(".tif.ovr").exists()
        assert detail["layer_name"] == layer
        assert client.delete(f"/api/images/delete/{image['id']}", headers=owner,
                             params={"image_version": image["image_version"]}).status_code == 200
        assert client.post(messages_url, headers=owner).json()["data"]["target"]["status"] == "deleted"
    _wait_for(lambda: not source.with_suffix(".tif.ovr").exists())
    assert _map_messages(client, other) == []


@pytest.mark.parametrize("replace", [False, True])
def test_late_map_can_only_clean_its_batch_after_image_deletion_or_replacement(uploads, raster, monkeypatch, replace):
    client, owner, _ = uploads
    payload = _payload(raster, chunk_size=512)
    _upload_all(client, owner, payload, raster)
    entered = Event()
    release = Event()
    publications = []
    layers = set()

    async def publish(path, layer):
        publications.append((path, layer))
        path.with_suffix(".tif.aux.xml").write_text("<PAMDataset/>")
        if len(publications) == 1:
            entered.set()
            if not await asyncio.to_thread(release.wait, 10):
                raise TimeoutError("测试未释放旧发布")
            assert path.read_bytes() == raster
        layers.add(layer)
        return f"https://example.test/wms/{layer}"

    async def remove(layer):
        layers.discard(layer)

    monkeypatch.setattr(map_publications, "publish_geotiff_layer", publish)
    monkeypatch.setattr(cleanup, "delete_geotiff_layer", remove)
    created = client.post("/api/images", headers=owner, data=_image_form(payload["uploadId"]))
    assert created.status_code == 200, created.text
    old = created.json()["data"]
    image_id = old["id"]
    try:
        assert entered.wait(5)
        old_source, old_layer = publications[0]
        if replace:
            new = {**_payload(raster, chunk_size=512), "purpose": "replace", "targetImageId": image_id,
                   "targetImageVersion": old["image_version"]}
            _upload_all(client, owner, new, raster)
            action = client.put(f"/api/images/{image_id}", headers=owner, data=_image_form(new["uploadId"]))
            assert action.status_code == 200, action.text
            current = action.json()["data"]
            assert current["content_version"] != old["content_version"] and current["layer_name"] is None
        else:
            action = client.delete(f"/api/images/delete/{image_id}", headers=owner, params={"image_version": old["image_version"]})
            assert action.status_code == 200, action.text
            assert client.get(f"/api/images/{image_id}", headers=owner).status_code == 404
        assert old_source.read_bytes() == raster
    finally:
        release.set()

    _wait_for(lambda: not old_source.exists() and not old_source.with_suffix(".tif.aux.xml").exists())
    assert old_layer not in layers
    if replace:
        current = _ready_image(client, owner, image_id)
        assert layers == {current["layer_name"]}
        new_source = storage.IMAGE_DIR / current["img_path"]
        assert new_source.read_bytes() == raster and new_source.with_suffix(".tif.aux.xml").exists()
    else:
        assert client.get(f"/api/images/{image_id}", headers=owner).status_code == 404
    messages = _wait_for(lambda: _map_messages(client, owner))
    assert sorted(item["outcome"] for item in messages) == (["cancelled", "success"] if replace else ["cancelled"])


def test_paused_upload_blocks_account_closure_until_cancelled(uploads, raster):
    client, owner, other = uploads
    owner_upload = _payload(b"12345678")
    other_upload = _payload(b"abcdefgh")
    for payload, headers in ((owner_upload, owner), (other_upload, other)):
        assert client.post(UPLOADS, json=payload, headers=headers).status_code == 200
        endpoint = f"{UPLOADS}/{payload['uploadId']}"
        assert client.put(f"{endpoint}/chunks/0", headers=headers, files={"chunk": ("part", b"abcd")}).status_code == 200
        paused = client.post(f"{endpoint}/pause", headers=headers)
        assert paused.json()["data"]["status"] == "paused"

    blocked = client.delete("/api/users/deleteUser", headers=owner)
    assert blocked.status_code == 409, blocked.text
    assert owner_upload["uploadId"] in blocked.text
    assert other_upload["uploadId"] not in blocked.text

    owner_endpoint = f"{UPLOADS}/{owner_upload['uploadId']}"
    assert client.delete(owner_endpoint, headers=owner).json()["data"]["status"] == "cancelled"
    assert confirm_account_closure(client, headers=owner).status_code == 200
    other_endpoint = f"{UPLOADS}/{other_upload['uploadId']}"
    assert client.get(other_endpoint, headers=other).json()["data"]["uploadedChunks"] == [0]


def test_account_closure_removes_expired_upload_storage_without_touching_other_sessions(uploads, raster):
    client, owner, other = uploads
    owner_upload = _payload(b"12345678")
    other_upload = _payload(b"abcdefgh")
    for payload, headers in ((owner_upload, owner), (other_upload, other)):
        assert client.post(UPLOADS, json=payload, headers=headers).status_code == 200
        endpoint = f"{UPLOADS}/{payload['uploadId']}"
        assert client.put(f"{endpoint}/chunks/0", headers=headers, files={"chunk": ("part", b"abcd")}).status_code == 200
    owner_storage_id = next(upload_id for upload_id in upload_sessions.iter_upload_session_ids()
                            if upload_sessions.load_session(upload_id)["file_hash"] == owner_upload["fileHash"])
    owner_journal = upload_sessions.session_dir(owner_storage_id) / upload_sessions.SESSION_META_FILE
    expired_at = time() - upload_sessions.UPLOAD_TTL_SECONDS - 1
    os.utime(owner_journal, (expired_at, expired_at))
    owner_endpoint = f"{UPLOADS}/{owner_upload['uploadId']}"
    assert client.get(owner_endpoint, headers=owner).json()["data"]["status"] == "expired"

    closed = confirm_account_closure(client, headers=owner)
    assert closed.status_code == 200, closed.text
    assert not owner_journal.parent.exists()
    other_endpoint = f"{UPLOADS}/{other_upload['uploadId']}"
    assert client.get(other_endpoint, headers=other).json()["data"]["uploadedChunks"] == [0]


def test_account_closure_counts_an_unconfirmed_upload_only_as_cleanup(uploads, raster):
    client, owner, _ = uploads
    paused_payload = _payload(b"12345678")
    assert client.post(UPLOADS, json=paused_payload, headers=owner).status_code == 200
    paused = client.post(f"{UPLOADS}/{paused_payload['uploadId']}/pause", headers=owner)
    assert paused.json()["data"]["status"] == "paused"

    legacy_payload = _payload(b"abcdefgh")
    for key in ("uploadId", "hashAlgorithm", "purpose"):
        del legacy_payload[key]
    started = client.post(UPLOADS, json=legacy_payload, headers=owner)
    assert started.status_code == 200, started.text
    storage_id = parse_upload_id(started.json()["data"]["uploadId"])
    metadata = upload_sessions.load_session(storage_id)
    upload_sessions.save_session(storage_id, {**metadata, "status": "completing"})

    preview = client.get("/api/users/deleteUser", headers=owner)
    assert preview.status_code == 200, preview.text
    assert {item["kind"]: item for item in preview.json()["data"]["blockers"]} == {
        "image_upload": {"kind": "image_upload", "count": 1,
                         "targets": [{"type": "upload", "id": paused_payload["uploadId"]}]},
        "cleanup": {"kind": "cleanup", "count": 1, "targets": []},
    }
    assert storage_id not in preview.text


def test_account_closure_waits_for_its_map_and_preserves_replaced_sidecar(uploads, raster, monkeypatch):
    client, owner, other = uploads
    payload = _payload(raster, chunk_size=512)
    _upload_all(client, owner, payload, raster)
    entered = Event()
    release = Event()

    async def publish(path, layer):
        path.with_suffix(".tif.aux.xml").write_bytes(b"original sidecar")
        path.with_suffix(".tif.ovr").write_bytes(b"original overview")
        entered.set()
        if not await asyncio.to_thread(release.wait, 10):
            raise TimeoutError("测试未释放发布")
        return f"https://example.test/wms/{layer}"

    monkeypatch.setattr(map_publications, "publish_geotiff_layer", publish)
    created = client.post("/api/images", headers=owner, data=_image_form(payload["uploadId"]))
    assert created.status_code == 200, created.text
    image = created.json()["data"]
    try:
        assert entered.wait(5)
        blocked = client.delete("/api/users/deleteUser", headers=owner)
        assert blocked.status_code == 409, blocked.text
        assert "地图预览仍在处理" in blocked.text
        assert client.get("/api/images", headers=other).status_code == 200
    finally:
        release.set()

    _ready_image(client, owner, image["id"])
    source = storage.IMAGE_DIR / image["img_path"]
    sidecar = source.with_suffix(".tif.aux.xml")
    unrelated = source.with_suffix(".unrelated")
    unrelated.write_bytes(b"different file at the same path")
    unrelated.replace(sidecar)
    closed = confirm_account_closure(client, headers=owner)
    assert closed.status_code == 200, closed.text
    assert not source.exists()
    assert not source.with_suffix(".tif.ovr").exists()
    assert sidecar.read_bytes() == b"different file at the same path"
    assert client.get("/api/images", headers=owner).status_code == 401
    assert client.get("/api/images", headers=other).status_code == 200


def test_cancel_during_save_reports_processing_then_original_result(uploads, raster, monkeypatch):
    client, owner, _ = uploads
    payload = _payload(raster, chunk_size=512)
    endpoint = _upload_all(client, owner, payload, raster)
    entered = Event()
    release = Event()
    merge = lifecycle._merge_tif

    def hold_merge(*args):
        entered.set()
        if not release.wait(10):
            raise TimeoutError("测试未释放原图合并")
        return merge(*args)

    monkeypatch.setattr(lifecycle, "_merge_tif", hold_merge)
    with ThreadPoolExecutor(max_workers=1) as callers:
        saving = callers.submit(client.post, "/api/images", headers=owner, data=_image_form(payload["uploadId"]))
        try:
            assert entered.wait(10)
            for method in (client.get, client.delete):
                response = method(endpoint, headers=owner)
                assert response.status_code == 200, response.text
                assert response.json()["data"]["status"] == "processing"
            for action in ("pause", "resume"):
                response = client.post(f"{endpoint}/{action}", headers=owner)
                assert response.status_code == 200, response.text
                assert response.json()["data"]["status"] == "processing"
            late = client.put(f"{endpoint}/chunks/0", headers=owner, files={"chunk": ("part", raster[:512])})
            assert late.status_code == 409, late.text
        finally:
            release.set()
        saved = saving.result(timeout=10)
    assert saved.status_code == 200, saved.text
    receipt = client.delete(endpoint, headers=owner).json()["data"]
    assert receipt["status"] == "saved"
    assert receipt["resultImageId"] == saved.json()["data"]["id"]
    assert client.post(f"{endpoint}/pause", headers=owner).json()["data"] == receipt


def test_expiry_leaves_a_session_in_use_by_a_receiving_chunk(uploads, monkeypatch, account_database):
    client, owner, _ = uploads
    payload = _payload(b"abcdefgh")
    assert client.post(UPLOADS, headers=owner, json=payload).status_code == 200
    endpoint = f"{UPLOADS}/{payload['uploadId']}"
    assert client.put(f"{endpoint}/chunks/0", headers=owner, files={"chunk": ("part", b"abcd")}).status_code == 200
    entered = Event()
    release = Event()
    save = upload_sessions.save_upload_chunk

    def hold_write(*args, **kwargs):
        entered.set()
        if not release.wait(10):
            raise TimeoutError("测试未释放分片写入")
        return save(*args, **kwargs)

    monkeypatch.setattr(upload_sessions, "save_upload_chunk", hold_write)
    with ThreadPoolExecutor(max_workers=1) as callers:
        receiving = callers.submit(
            client.put, f"{endpoint}/chunks/1", headers=owner, files={"chunk": ("part", b"efgh")},
        )
        try:
            assert entered.wait(10)
            meta_file, = upload_sessions.TMP_UPLOAD_DIR.glob("*/session.json")
            os.utime(meta_file, (1, 1))
            asyncio.run(upload_sessions.cleanup_expired_tmp_uploads(account_database[-1]))
            assert client.get(endpoint, headers=owner).json()["data"]["uploadedChunks"] == [0]
        finally:
            release.set()
        accepted = receiving.result(timeout=10)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["data"]["status"] == "awaiting_confirmation"


@pytest.mark.parametrize("end_status", ["cancelled", "expired"])
def test_closed_upload_number_cannot_reuse_parts(uploads, end_status, account_database):
    client, owner, _ = uploads
    payload = _payload(b"abcdefgh")
    assert client.post(UPLOADS, json=payload, headers=owner).status_code == 200
    endpoint = f"{UPLOADS}/{payload['uploadId']}"
    assert client.put(f"{endpoint}/chunks/0", files={"chunk": ("part", b"abcd")}, headers=owner).status_code == 200
    if end_status == "cancelled":
        terminal = client.delete(endpoint, headers=owner)
        assert not list(upload_sessions.TMP_UPLOAD_DIR.rglob("*.part"))
    else:
        assert client.post(f"{endpoint}/pause", headers=owner).json()["data"]["status"] == "paused"
        for path in upload_sessions.TMP_UPLOAD_DIR.glob("*/session.json"):
            os.utime(path, (1, 1))
        # The receipt confirms expiry even before the periodic filesystem cleanup runs.
        terminal = client.get(endpoint, headers=owner)
        assert client.post(f"{endpoint}/resume", headers=owner).json()["data"] == terminal.json()["data"]
        asyncio.run(upload_sessions.cleanup_expired_tmp_uploads(account_database[-1]))
        assert not list(upload_sessions.TMP_UPLOAD_DIR.rglob("*.part"))
    assert terminal.json()["data"]["status"] == end_status
    assert client.get(endpoint, headers=owner).json()["data"] == terminal.json()["data"]
    assert client.post(UPLOADS, json=payload, headers=owner).json()["data"] == terminal.json()["data"]
    late = client.put(f"{endpoint}/chunks/1", files={"chunk": ("part", b"efgh")}, headers=owner)
    assert late.status_code == 409, late.text
    new = client.post(UPLOADS, json={**payload, "uploadId": uuid4().hex}, headers=owner)
    assert new.json()["data"]["uploadedChunks"] == []


@pytest.mark.parametrize("committed", [True, False], ids=["committed", "rolled-back"])
def test_receipt_resolves_uncertain_database_commit(
    uploads, raster, account_database, monkeypatch, committed,
):
    client, owner, _ = uploads
    sessions = account_database[-1]
    payload = _payload(raster, chunk_size=512)
    endpoint = _upload_all(client, owner, payload, raster)
    form = _image_form(payload["uploadId"], "确认丢失的影像")

    async def connection_with_lost_confirmation():
        async with sessions() as db:
            commit = db.commit

            async def commit_with_lost_confirmation():
                if committed:
                    await commit()
                raise OSError("测试丢弃数据库提交确认")

            db.commit = commit_with_lost_confirmation
            yield db

    with monkeypatch.context() as overrides:
        overrides.setitem(client.app.dependency_overrides, get_db, connection_with_lost_confirmation)
        with pytest.raises(OSError, match="测试丢弃数据库提交确认"):
            client.post("/api/images", headers=owner, data=form)

    asyncio.run(recovery.recover_cleanup_operations(sessions))
    receipt = client.get(endpoint, headers=owner).json()["data"]
    if committed:
        assert receipt["status"] == "saved"
        assert not list(upload_sessions.TMP_UPLOAD_DIR.rglob("*.part"))
    else:
        assert receipt["status"] == "awaiting_confirmation"
        assert list(upload_sessions.TMP_UPLOAD_DIR.rglob("*.part"))
    retry = client.post("/api/images", headers=owner, data=form)
    assert retry.status_code == 200, retry.text
    image_id = retry.json()["data"]["id"]
    if committed:
        assert image_id == receipt["resultImageId"]
    catalog = client.get("/api/images", headers=owner).json()["data"]
    assert [row["id"] for row in catalog["items"] if row["image_name"] == form["imageName"]] == [image_id]


def test_replacement_checks_target_and_replays_only_the_original_version(uploads, raster):
    client, owner, other = uploads
    source = _payload(raster, chunk_size=512)
    _upload_all(client, owner, source, raster)
    target_row = client.post("/api/images", headers=owner, data=_image_form(source["uploadId"])).json()["data"]
    target_id = target_row["id"]
    payload = _payload(raster, chunk_size=512)
    payload.update(purpose="replace", targetImageId=target_id, targetImageVersion=target_row["image_version"])
    payload["hashAlgorithm"] = "sha256-parts-v1"
    payload["fileHash"] = sha256(b"".join(
        sha256(raster[start:start + 512]).digest() for start in range(0, len(raster), 512)
    )).hexdigest()
    endpoint = _upload_all(client, owner, payload, raster)
    assert client.get(endpoint, headers=other).status_code == 404
    form = _image_form(payload["uploadId"], "替换的影像")
    wrong_purpose = client.post("/api/images", headers=owner, data=form)
    wrong_target = client.put(f"/api/images/{target_id + 1}", headers=owner, data=form)
    assert wrong_purpose.status_code == 409, wrong_purpose.text
    assert wrong_target.status_code == 409, wrong_target.text
    target = f"/api/images/{target_id}"
    result = client.put(target, headers=owner, data=form)
    assert result.status_code == 200, result.text
    image = result.json()["data"]
    assert (storage.IMAGE_DIR / image["img_path"]).read_bytes() == raster
    current = _ready_image(client, owner, target_id)
    assert client.put(target, headers=owner, data=form).json()["data"] == current

    newer = {**payload, "uploadId": uuid4().hex, "targetImageVersion": image["image_version"]}
    _upload_all(client, owner, newer, raster)
    updated = client.put(target, headers=owner, data=_image_form(newer["uploadId"], "再次替换"))
    assert updated.status_code == 200, updated.text
    assert updated.json()["data"]["content_version"] != image["content_version"]
    old = client.put(target, headers=owner, data=form)
    assert old.status_code == 409, old.text
    assert old.json()["data"]["error_code"] == "UPLOAD_RESULT_CHANGED"
    receipt = client.get(endpoint, headers=owner).json()["data"]
    assert receipt["status"] == "saved"
    assert receipt["resultState"] == "replaced"
    assert receipt["resultImageId"] == target_id
    assert receipt["resultContentVersion"] == image["content_version"]


def test_corrupt_parts_cannot_save_and_original_parts_can_be_resent(uploads, raster):
    client, owner, _ = uploads
    payload = _payload(raster, chunk_size=512)
    endpoint = _upload_all(client, owner, payload, raster)
    corrupt = bytes([raster[0] ^ 1]) + raster[1:512]
    accepted_part = client.put(f"{endpoint}/chunks/0", headers=owner, files={"chunk": ("part", corrupt)})
    assert accepted_part.status_code == 200, accepted_part.text
    form = _image_form(payload["uploadId"], "核对收到的分片")
    rejected = client.post("/api/images", headers=owner, data=form)
    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["data"]["error_code"] == "UPLOAD_FILE_MISMATCH"
    pending = client.get(endpoint, headers=owner).json()["data"]
    assert pending["status"] == "uploading"
    assert pending["uploadedChunks"] == []
    assert not list(storage.IMAGE_DIR.glob("*.tif"))
    _upload_all(client, owner, payload, raster)
    saved = client.post("/api/images", headers=owner, data=form)
    assert saved.status_code == 200, saved.text
    assert (storage.IMAGE_DIR / saved.json()["data"]["img_path"]).read_bytes() == raster
