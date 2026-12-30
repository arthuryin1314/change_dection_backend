import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from hashlib import md5, sha256
import os
from threading import Event
from uuid import uuid4

import numpy as np
import pytest

from config.db_config import get_db
from services.image import lifecycle, storage, upload_sessions
from services.resource import cleanup, recovery
from tests.support.accounts import LEGACY_PASSWORD, VERIFIED_PHONE, authorization, login
from tests.support.postgres import POSTGRES_MARKS
from tests.support.rasters import write_raster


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

    monkeypatch.setattr(lifecycle, "publish_geotiff_layer", publish)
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
    assert replay.json()["data"] == image
    changed = client.post("/api/images", headers=owner, data={**form, "imageName": "其他名称"})
    assert changed.status_code == 409, changed.text
    assert changed.json()["data"]["error_code"] == "UPLOAD_ID_CONFLICT"
    catalog = client.get("/api/images", headers=owner).json()["data"]
    assert [row["id"] for row in catalog["items"] if row["image_name"] == form["imageName"]] == [image["id"]]

    removed = client.delete(f"/api/images/delete/{image['id']}", headers=owner)
    assert removed.status_code == 200, removed.text
    assert client.get(endpoint, headers=owner).json()["data"] == {**receipt, "resultState": "deleted"}
    retry_deleted = client.post("/api/images", headers=owner, data=form)
    assert retry_deleted.status_code == 409, retry_deleted.text
    assert retry_deleted.json()["data"]["error_code"] == "UPLOAD_RESULT_CHANGED"


def test_cancel_during_save_reports_processing_then_original_result(uploads, raster, monkeypatch):
    client, owner, _ = uploads
    payload = _payload(raster, chunk_size=512)
    endpoint = _upload_all(client, owner, payload, raster)
    entered = Event()
    release = Event()
    publish = lifecycle.publish_geotiff_layer

    async def hold_publication(path, layer_name):
        entered.set()
        if not await asyncio.to_thread(release.wait, 10):
            raise TimeoutError("测试未释放 GeoServer 发布")
        return await publish(path, layer_name)

    monkeypatch.setattr(lifecycle, "publish_geotiff_layer", hold_publication)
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
    target_id = client.get("/api/images", headers=owner).json()["data"]["items"][0]["id"]
    payload = _payload(raster, chunk_size=512)
    payload.update(purpose="replace", targetImageId=target_id)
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
    assert client.put(target, headers=owner, data=form).json()["data"] == image

    newer = {**payload, "uploadId": uuid4().hex}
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
