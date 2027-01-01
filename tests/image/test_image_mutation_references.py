import asyncio
from concurrent.futures import ThreadPoolExecutor
from hashlib import md5
from shutil import copyfile
from uuid import uuid4

import pytest
import rasterio

from router.image.routes import router as image_router
from services.change import submissions
from services.image import map_publications, storage
from services.resource import cleanup
from tests.support.binary_change import BinaryContainers, TASKS, consumer, pair, register_binary
from tests.support.inference import Containers, pause_input_preparation, register, worker
from tests.support.postgres import POSTGRES_MARKS


pytestmark = [*POSTGRES_MARKS, pytest.mark.parametrize("inference_env", ["orm"], indirect=True)]
KINDS = ["identification", "classification_change", "binary_change"]
UPLOADS = "/api/images/uploads"


@pytest.fixture
def images(inference_env, monkeypatch):
    env = inference_env
    with rasterio.open(env.source, "r+") as dataset:
        dataset.crs = "EPSG:32651"
    env.client.app.include_router(image_router)
    monkeypatch.setattr(storage, "IMAGE_DIR", env.root)
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: None)

    async def publish(_source, layer):
        return f"https://example.test/{layer}"

    async def delete(_layer):
        pass

    monkeypatch.setattr(map_publications, "publish_geotiff_layer", publish)
    monkeypatch.setattr(cleanup, "delete_geotiff_layer", delete)
    return env


def _data(response, expected=200):
    assert response.status_code == expected, response.text
    return response.json()["data"]


def _submission(env, kind):
    selected = {"image_id": env.image_id} if kind == "identification" else pair(env)
    versions = {
        key.replace("image_id", "image_content_version"): _data(env.client.get(f"/api/images/{image_id}"))["content_version"]
        for key, image_id in selected.items()
    }
    assert all(versions.values())
    request_id = str(uuid4())
    if kind == "identification":
        return "/api/identification-results", {**selected, **versions, "request_id": request_id, "model_id": register(env)["model_id"]}
    if kind == "binary_change":
        versions = {key.replace("_image_content_version", "_content_version"): version for key, version in versions.items()}
        return TASKS, {**selected, **versions, "request_id": request_id, "model_id": register_binary(env)["model_id"]}
    return "/api/change-results", {
        **selected, **versions, "request_id": request_id, "model_id": register(env)["model_id"],
    }


def _replacement(env, preview):
    source = env.source.read_bytes()
    payload = {
        "uploadId": uuid4().hex, "fileName": "替换.tif", "fileSize": len(source), "chunkSize": len(source),
        "totalChunks": 1, "hashAlgorithm": "md5", "fileHash": md5(source).hexdigest(), "purpose": "replace",
        "targetImageId": preview["image_id"], "targetImageVersion": preview["image_version"],
    }
    _data(env.client.post(UPLOADS, json=payload))
    part = env.client.put(f"{UPLOADS}/{payload['uploadId']}/chunks/0", files={"chunk": ("part", source)})
    assert _data(part)["status"] == "awaiting_confirmation"
    return payload


@pytest.mark.parametrize("kind", KINDS)
def test_task_accepted_after_preview_blocks_existing_replacement_and_delete(images, kind):
    env = images
    endpoint, request = _submission(env, kind)
    image_url = f"/api/images/{env.image_id}"
    preview = _data(env.client.get(f"{image_url}/mutation-preview"))
    assert preview["references"] == []
    upload = _replacement(env, preview)
    _data(env.client.post(endpoint, json=request), 202)
    [task] = _data(env.client.get("/api/tasks"))["items"]
    references = _data(env.client.get(f"{image_url}/mutation-preview"))["references"]
    assert [(ref["kind"], ref["task_id"], ref["history_available"]) for ref in references] == [(kind, task["id"], False)]
    delete_url = f"/api/images/delete/{env.image_id}"
    for blocked in (
        env.client.put(image_url, data={"uploadId": upload["uploadId"]}),
        env.client.delete(delete_url, params={"image_version": preview["image_version"]}),
        env.client.delete(delete_url),
        env.client.post(UPLOADS, json=upload),
    ):
        assert _data(blocked, 409) == {**preview, "error_code": "IMAGE_REFERENCED", "references": references}
    assert _data(env.client.put(image_url, data={"imageName": "修改资料"}))["image_name"] == "修改资料"
    assert env.source.is_file()
    task_url = f"/api/tasks/{task['id']}"
    _data(env.client.post(f"{task_url}/cancel", json={"expected_attempt_no": 1}))
    cancelled = _data(env.client.get(f"{image_url}/mutation-preview"))
    assert [(ref["task_id"], ref["status"]) for ref in cancelled["references"]] == [(task["id"], "CANCELLED")]
    for blocked in (
        env.client.put(image_url, data={"uploadId": upload["uploadId"]}),
        env.client.delete(delete_url, params={"image_version": cancelled["image_version"]}),
    ):
        assert _data(blocked, 409) == {**cancelled, "error_code": "IMAGE_REFERENCED"}
    removed = _data(env.client.post(f"{task_url}/removal-preview"))
    _data(env.client.post(f"{task_url}/remove", json={"confirmation_token": removed["confirmation_token"]}))
    cleared = _data(env.client.get(f"{image_url}/mutation-preview"))
    assert cleared["references"] == []
    _data(env.client.delete(delete_url, params={"image_version": cleared["image_version"]}))
    assert not env.source.exists()
    assert _data(env.client.get(f"{UPLOADS}/{upload['uploadId']}"))["status"] == "expired"


@pytest.mark.parametrize("kind", KINDS)
def test_stale_task_selection_is_rejected_when_replacement_wins(images, monkeypatch, kind):
    env = images
    endpoint, request = _submission(env, kind)
    image_url = f"/api/images/{env.image_id}"
    preview = _data(env.client.get(f"{image_url}/mutation-preview"))
    upload = _replacement(env, preview)
    prepared, resume = pause_input_preparation(monkeypatch, env.source)
    with ThreadPoolExecutor() as pool:
        admission = pool.submit(env.client.post, endpoint, json=request)
        try:
            assert prepared.wait(5)
            saved = _data(env.client.put(image_url, data={"uploadId": upload["uploadId"]}))
            assert saved["image_version"] != preview["image_version"]
        finally:
            resume.set()
        rejected = admission.result(timeout=5)
    assert _data(rejected, 409)["error_code"] in {"INPUT_CONTENT_CHANGED", "INPUT_VERSION_UNAVAILABLE"}
    assert _data(env.client.get(f"{image_url}/mutation-preview"))["references"] == []


def test_binary_history_is_listed_when_an_old_execution_disagrees_with_saved_history(images):
    env = images
    endpoint, request = _submission(env, "binary_change")
    result = _data(env.client.post(endpoint, json=request), 202)
    result_id = result["task_id"]
    assert asyncio.run(consumer(env, BinaryContainers()).run_once())
    # A legacy execution can carry a failure while the result still records a saved history.
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE inference_jobs SET status = 'TIMEOUT' WHERE binary_result_id = %s", (result_id,))
    history = _data(env.client.get(f"{endpoint}/history"))
    assert history["total"] == 1
    [reference] = _data(env.client.get(f"/api/images/{env.image_id}/mutation-preview"))["references"]
    assert reference["business_id"] == result_id
    assert reference["status"] == "TIMEOUT"
    assert reference["history_available"] is True


def test_removing_one_task_keeps_an_old_failed_reference_and_same_bytes_are_independent(images):
    env = images
    for kind in ("identification", "binary_change"):
        endpoint, request = _submission(env, kind)
        _data(env.client.post(endpoint, json=request), 202)
    runtime = Containers()
    runtime.failure = "TIMEOUT"
    assert asyncio.run(worker(env, runtime).run_once())

    with env.connection.cursor() as cursor:
        cursor.execute("INSERT INTO images (user_id, image_name, img_path) VALUES (%s, '同文件独立登记', %s) RETURNING id",
                       (env.user.id, str(env.source)))
        duplicate_id, = cursor.fetchone()
    duplicate = _data(env.client.get(f"/api/images/{duplicate_id}/mutation-preview"))
    assert duplicate["references"] == []
    _data(env.client.delete(f"/api/images/delete/{duplicate_id}", params={"image_version": duplicate["image_version"]}))
    assert env.source.is_file()

    preview_url = f"/api/images/{env.image_id}/mutation-preview"
    assert {row["kind"] for row in _data(env.client.get(preview_url))["references"]} == {"binary_change", "identification"}
    tasks = {task["kind"]: task for task in _data(env.client.get("/api/tasks"))["items"]}
    for kind in ("binary_change", "identification"):
        task_url = f"/api/tasks/{tasks[kind]['id']}"
        if kind == "binary_change":
            _data(env.client.post(f"{task_url}/cancel", json={"expected_attempt_no": 1}))
        removal = _data(env.client.post(f"{task_url}/removal-preview"))
        _data(env.client.post(f"{task_url}/remove", json={"confirmation_token": removal["confirmation_token"]}))
        if kind == "binary_change":
            [reference] = _data(env.client.get(preview_url))["references"]
            assert reference["task_id"] == tasks["identification"]["id"]
            assert reference["status"] == "FAILED"
            blocked = env.client.delete(f"/api/images/delete/{env.image_id}")
            assert _data(blocked, 409)["error_code"] == "IMAGE_REFERENCED"
    assert _data(env.client.get(preview_url))["references"] == []
    assert _data(env.client.get("/api/notifications"))["items"]


def test_removed_shared_identification_protects_worker_source_only_until_failure_finishes(images):
    env = images
    shared_source = env.root / "shared.tif"
    copyfile(env.source, shared_source)
    with env.connection.cursor() as cursor:
        cursor.execute("INSERT INTO images (user_id, image_name, img_path) VALUES (%s, '同内容另存', %s) RETURNING id",
                       (env.user.id, str(shared_source)))
        other_image, = cursor.fetchone()
    endpoint = "/api/identification-results"
    model_id = register(env)["model_id"]
    primary, other = [
        _data(env.client.post(endpoint, json={"image_id": image_id, "model_id": model_id, "request_id": str(uuid4())}), 202)
        for image_id in (env.image_id, other_image)
    ]
    runtime = Containers()
    runtime.failure = "TIMEOUT"
    runtime.release.clear()
    preview_url = f"/api/images/{env.image_id}/mutation-preview"
    delete_url = f"/api/images/delete/{env.image_id}"
    with ThreadPoolExecutor() as pool:
        execution = pool.submit(lambda: asyncio.run(worker(env, runtime).run_once()))
        try:
            assert runtime.started.wait(10)
            task = f"/api/tasks/{primary['task_id']}"
            stopped = _data(env.client.post(f"{task}/stop", json={"expected_attempt_no": 1}))
            assert stopped["status"] == "STOPPED" and stopped["stop_preserves_shared_work"]
            removal = _data(env.client.post(f"{task}/removal-preview"))
            _data(env.client.post(f"{task}/remove", json={"confirmation_token": removal["confirmation_token"]}))
            assert env.client.get(task).status_code == 404
            running = _data(env.client.get(preview_url))
            [reference] = running["references"]
            assert reference["business_id"] == primary["result_id"]
            assert reference["task_id"] is None
            denied = env.client.delete(delete_url, params={"image_version": running["image_version"]})
            assert _data(denied, 409)["error_code"] == "IMAGE_REFERENCED"
            assert env.source.is_file()
        finally:
            runtime.release.set()
        assert execution.result(timeout=20)

    cleared = _data(env.client.get(preview_url))
    assert cleared["references"] == []
    _data(env.client.delete(delete_url, params={"image_version": cleared["image_version"]}))
    assert not env.source.exists()
    assert shared_source.is_file()
    [remaining] = _data(env.client.get(f"/api/images/{other_image}/mutation-preview"))["references"]
    assert (remaining["task_id"], remaining["status"]) == (other["task_id"], "FAILED")
    assert _data(env.client.get(f"{endpoint}/{other['result_id']}"))["status"] == "FAILED"
