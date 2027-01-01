import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
from fastapi.responses import FileResponse

from models.change_results import ChangeResult
from services.binary_change import results as binary_results
from services.change import downloads as comparison_downloads
from services.change.mapping_execution import MAPPING_OPERATION
from services.exports import artifacts, storage
from services.exports.change_zip_artifacts import product as zip_product
from services.exports.change_zip_lifecycle import ChangeZipLifecycle
from services.notifications.operations import register_operation
from services.identification.vector_export import IdentificationVectorSource
from services.personal_tasks.attempts import accept_task, record_comparison_outcome
from services.resource import files
from services.resource.recovery import recover_cleanup_operations
from tests.support.binary_change import BinaryContainers, consumer, pair, register_binary, submit
from tests.support.identification import seed_legacy_result
from tests.support.vector_exports import VECTOR_URL, vector_request


pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("regeneration", [False, True], ids=["initial-map", "regeneration"])
def test_delete_during_mapping_settles_only_the_inflight_operation(inference_env, regeneration):
    env = inference_env
    now = datetime.now(timezone.utc)

    async def accept_comparison():
        async with env.sessions.begin() as db:
            row = ChangeResult(
                user_id=env.user.id, request_id=str(uuid4()), calculation_version="1", grid_policy_version="1",
                status="PROCESSING", phase="GENERATING_ARTIFACTS", lease_owner="history-101", started_at=now,
                heartbeat_at=now, mapping_status="RUNNING", matrix_m2={"1": {"2": 9}}, calculated_at=now,
            )
            db.add(row)
            await db.flush()
            await accept_task(db, user_id=env.user.id, kind="classification_change", business_id=str(row.id), now=now)
            if regeneration:
                await record_comparison_outcome(db, row.id, now)
                row.mapping_operation_id = await register_operation(db, operation_type=MAPPING_OPERATION,
                                                                    initiator_id=env.user.id)
            row.mapping_attempt_id = row.mapping_operation_id or uuid4()
            return row.id

    result_id = env.client.portal.call(accept_comparison)
    history = "/api/change-results/history"
    preview = env.client.post(f"{history}/delete-preview", json={"result_ids": [result_id]})
    assert preview.status_code == 200, preview.text
    token = preview.json()["data"]["confirmation_token"]
    response = env.client.post(f"{history}/delete-confirm", json={"confirmation_token": token})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["deleted_ids"] == [result_id]

    messages = env.client.get("/api/notifications").json()["data"]["items"]
    assert [message["outcome"] for message in messages] == (["partial", "success"] if regeneration else ["partial"])
    assert "历史已删除" in messages[0]["reason"]
    for message in messages:
        opened = env.client.post(f"/api/notifications/{message['id']}/open")
        assert opened.json()["data"]["target"]["status"] == "deleted"


def test_delete_waits_for_open_result_artifact_stream(download_case, monkeypatch):
    env, result_id, directory = download_case
    history = "/api/change-results/history"
    url = f"{history}/{result_id}/artifacts/legend.json"
    product = directory / "legend.json"
    contents = product.read_bytes()
    began, resume = Event(), Event()
    original = FileResponse.__call__

    async def pause_stream(self, scope, receive, send):
        async def observe(message):
            if message["type"] == "http.response.start":
                began.set()
                assert await asyncio.to_thread(resume.wait, 10)
            await send(message)

        await original(self, scope, receive, observe)

    monkeypatch.setattr(FileResponse, "__call__", pause_stream)
    with ThreadPoolExecutor(1) as threads:
        request = threads.submit(env.client.get, url)
        try:
            assert began.wait(10)
            preview = env.client.post(f"{history}/delete-preview", json={"result_ids": [result_id]})
            response = env.client.post(f"{history}/delete-confirm", json={
                "confirmation_token": preview.json()["data"]["confirmation_token"],
            })
            assert response.status_code == 200, response.text
            assert env.client.get(url).status_code == 404
            assert product.read_bytes() == contents
        finally:
            resume.set()
        assert request.result(timeout=10).content == contents
    env.client.portal.call(recover_cleanup_operations, env.sessions)
    assert not product.exists()


@pytest.mark.parametrize("kind", ["comparison", "binary"])
def test_delete_during_artifact_verification_prevents_a_new_download(inference_env, request, monkeypatch, kind):
    env = inference_env
    history = "/api/change-results/history"
    if kind == "binary":
        model = register_binary(env)
        task_id = submit(env, {**pair(env), "model_id": model["model_id"]})["task_id"]
        assert asyncio.run(consumer(env, BinaryContainers()).run_once())
        result_id = f"binary:{task_id}"
        url = f"/api/binary-change-tasks/{task_id}/result/raster"
        product = env.binary_root / task_id / "binary.tif"
        service, check = binary_results, "inspect_saved_raster"
    else:
        _, result_id, directory = request.getfixturevalue("download_case")
        url = f"{history}/{result_id}/artifacts/legend.json"
        product = directory / "legend.json"
        service, check = comparison_downloads, "readable_artifact_path"

    verified, resume = Event(), Event()
    inspect = getattr(service, check)

    def pause_after_verifying(*args, **kwargs):
        result = inspect(*args, **kwargs)
        verified.set()
        assert resume.wait(10)
        return result

    monkeypatch.setattr(service, check, pause_after_verifying)
    preview = env.client.post(f"{history}/delete-preview", json={"result_ids": [result_id]})
    with ThreadPoolExecutor(2) as threads:
        download = threads.submit(env.client.get, url)
        try:
            assert verified.wait(10)
            delete = threads.submit(env.client.post, f"{history}/delete-confirm", json={
                "confirmation_token": preview.json()["data"]["confirmation_token"],
            })
            assert delete.result(timeout=5).json()["data"]["deleted_ids"] == [result_id]
        finally:
            resume.set()
        assert download.result(timeout=10).status_code == 404
    assert not product.exists()


def test_artifact_verified_before_same_name_replacement_cannot_start_download(download_case, monkeypatch):
    env, result_id, directory = download_case
    url = f"/api/change-results/history/{result_id}/artifacts/legend.json"
    read = comparison_downloads.readable_artifact_path

    def replace_after_verifying(*args, **kwargs):
        path = read(*args, **kwargs)
        renamed = directory / "previous-legend.json"
        path.replace(renamed)
        path.write_bytes(renamed.read_bytes())
        return path

    with monkeypatch.context() as changed:
        changed.setattr(comparison_downloads, "readable_artifact_path", replace_after_verifying)
        denied = env.client.get(url)
    assert denied.status_code == 409, denied.text
    assert denied.json()["data"]["error_code"] == "ARTIFACT_UNAVAILABLE"
    assert env.client.get(url).status_code == 200


def test_delete_during_zip_preparation_stops_without_late_publication(download_case, monkeypatch):
    env, result_id, _ = download_case
    history = "/api/change-results/history"
    export_id = env.client.post("/api/exports/change-zip", json={"result_id": str(result_id)}).json()["data"]["id"]
    worker = env.client.app.state.change_zip
    prepared, resume = Event(), Event()
    prepare = storage.prepare_product

    def pause_after_compression(*args):
        result = prepare(*args)
        prepared.set()
        assert resume.wait(10)
        return result

    monkeypatch.setattr(storage, "prepare_product", pause_after_compression)
    with ThreadPoolExecutor(1) as threads:
        work = threads.submit(env.client.portal.call, worker.process_next)
        try:
            assert prepared.wait(10)
            preview = env.client.post(f"{history}/delete-preview", json={"result_ids": [result_id]})
            response = env.client.post(f"{history}/delete-confirm", json={
                "confirmation_token": preview.json()["data"]["confirmation_token"],
            })
            assert response.status_code == 200, response.text
            assert env.client.get("/api/notifications").json()["data"]["items"] == []
        finally:
            resume.set()
        assert work.result(timeout=10)
    assert not zip_product(export_id).exists()
    env.client.portal.call(worker.cleanup_once)
    assert not zip_product(export_id).parent.exists()
    [message] = env.client.get("/api/notifications").json()["data"]["items"]
    assert message["outcome"] == "stopped"
    assert env.client.post(f"/api/notifications/{message['id']}/open").json()["data"]["target"]["status"] == "deleted"


def test_restarted_export_cleanup_does_not_unlink_a_same_named_replacement(download_case, monkeypatch):
    env, result_id, _ = download_case
    history = "/api/change-results/history"
    export_id = env.client.post("/api/exports/change-zip", json={"result_id": str(result_id)}).json()["data"]["id"]
    worker = env.client.app.state.change_zip
    assert env.client.portal.call(worker.process_next)
    product = zip_product(export_id)
    grant = env.client.post(f"/api/exports/change-zip/{export_id}/download").json()["data"]["url"]
    preview = env.client.post(f"{history}/delete-preview", json={"result_ids": [result_id]})
    response = env.client.post(f"{history}/delete-confirm", json={
        "confirmation_token": preview.json()["data"]["confirmation_token"],
    })
    assert response.status_code == 200, response.text
    denied = env.client.get(grant)
    assert denied.status_code == 404
    assert denied.json()["data"]["error_code"] == "EXPORT_SOURCE_DELETED"
    original_remove = files.remove_file

    def occupied(path, identity):
        return False if path == product else original_remove(path, identity)

    with monkeypatch.context() as busy:
        busy.setattr(files, "remove_file", occupied)
        env.client.portal.call(worker.cleanup_once)
    assert product.is_file()
    product.unlink()
    product.write_bytes(b"a different file at the same path")
    restarted = ChangeZipLifecycle(env.sessions)
    env.client.portal.call(restarted.recover)
    assert product.read_bytes() == b"a different file at the same path"
    assert list(product.parent.iterdir()) == [product]


class _VectorWaitingForStop(IdentificationVectorSource):
    def generate(self, stage, file_format, *, checkpoint=None):
        assert self.classes is not None
        marker = self.classes.with_name("vector-started")
        marker.touch()
        deadline = monotonic() + 8
        while monotonic() < deadline:
            if checkpoint is not None:
                checkpoint()
            sleep(0.02)
        raise AssertionError("取消后矢量计算仍未退出")


def test_delete_signals_a_running_vector_process(inference_env, monkeypatch):
    env = inference_env
    result_id = seed_legacy_result(env, status="SUCCEEDED")
    history = "/api/identification-results/history"
    load_source = artifacts._SOURCE_LOADERS["identification"]

    async def load_vector_with_interruption(db, user_id, requested_id):
        source = await load_source(db, user_id, requested_id)
        if source is None or requested_id != result_id:
            return source
        return _VectorWaitingForStop(source.fingerprint, source.name, source.classes, source.valid_mask)

    monkeypatch.setitem(artifacts._SOURCE_LOADERS, "identification", load_vector_with_interruption)
    export = env.client.post(VECTOR_URL, json=vector_request("identification", result_id))
    assert export.status_code == 202, export.text
    other_result = seed_legacy_result(env, status="SUCCEEDED")
    other = env.client.post(VECTOR_URL, json=vector_request("identification", other_result))
    assert other.status_code == 202, other.text
    other_export_id = other.json()["data"]["id"]
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT classes_path FROM classification_results WHERE id=%s", (result_id,))
        marker = Path(cursor.fetchone()[0]).with_name("vector-started")
    worker = env.client.app.state.vector_exports
    with ThreadPoolExecutor(1) as threads:
        work = threads.submit(env.client.portal.call, worker.process_next)
        deadline = monotonic() + 10
        while not marker.is_file() and monotonic() < deadline:
            sleep(0.02)
        assert marker.is_file()
        preview = env.client.post(f"{history}/delete-preview", json={"result_ids": [result_id]})
        response = env.client.post(f"{history}/delete-confirm", json={
            "confirmation_token": preview.json()["data"]["confirmation_token"],
        })
        assert response.status_code == 200, response.text
        assert work.result(timeout=4)
    [message] = env.client.get("/api/notifications").json()["data"]["items"]
    assert message["outcome"] == "stopped"
    assert env.client.post(f"/api/notifications/{message['id']}/open").json()["data"]["target"]["status"] == "deleted"
    env.client.portal.call(worker.cleanup_once)
    assert not artifacts.directory(export.json()["data"]["id"]).exists()
    assert env.client.portal.call(worker.process_next)
    assert env.client.get(f"/api/exports/{other_export_id}").json()["data"]["status"] == "ready"
