"""Submission recovery through the identification HTTP API and the isolated database."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
import rasterio
from sqlalchemy import event

from tests.support.binary_change import pair
from tests.support.inference import Containers, GPU_IMAGE, gpu_package, register, switch_owner, worker
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS
RESULTS = "/api/identification-results"


def test_lost_receipt_recovers_original_selection_and_rejects_reusing_its_number(inference_env):
    env = inference_env
    model = register(env)
    request_id = str(uuid4())
    status_url = f"{RESULTS}/requests/{request_id}"
    unknown = env.client.get(status_url)
    assert unknown.status_code == 404
    assert unknown.headers["Cache-Control"] == "no-store"
    assert unknown.json()["data"]["error_code"] == "IDENTIFICATION_REQUEST_UNKNOWN"

    submitted = {"request_id": request_id, "image_id": env.image_id, "model_id": model["model_id"]}
    response = env.client.post(RESULTS, json=submitted)
    assert response.status_code == 202, response.text
    engine = env.sessions.kw["bind"].sync_engine
    statements = []

    def collect(_connection, _cursor, statement, *_):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", collect)
    try:
        recovered = env.client.get(status_url)
    finally:
        event.remove(engine, "before_cursor_execute", collect)
    assert recovered.status_code == 200, recovered.text
    assert recovered.headers["Cache-Control"] == "no-store"
    original = recovered.json()["data"]
    assert original["request_id"] == request_id
    assert original["source"]["image"]["id"] == env.image_id
    assert original["source"]["model"]["version"] == "1.0.0"
    assert original["task_id"] > 0 and original["attempt_no"] == 1
    assert original["result_id"] == response.json()["data"]["result_id"]
    assert original["task_status"] == "QUEUED" and original["queue_position"] == 1
    assert len(statements) <= 6, "按号找回排队识别任务的数据库往返超出预算"
    assert env.client.post(RESULTS, json=submitted).json()["data"]["result_id"] == original["result_id"]

    conflicting = env.client.post(RESULTS, json={**submitted, "image_id": env.image_id + 1000})
    assert conflicting.status_code == 409, conflicting.text
    assert conflicting.json()["data"]["error_code"] == "REQUEST_ID_CONFLICT"


def test_normal_submit_keeps_failures_separate_and_explicit_retry_extends_only_the_named_task(inference_env):
    env = inference_env
    model = register(env)
    inputs = {"image_id": env.image_id, "model_id": model["model_id"]}
    first = env.client.post(RESULTS, json={**inputs, "request_id": str(uuid4())}).json()["data"]
    containers = Containers()
    containers.failure = "INVALID_OUTPUT"
    executor = worker(env, containers)
    assert asyncio.run(executor.run_once())
    second = env.client.post(RESULTS, json={**inputs, "request_id": str(uuid4())}).json()["data"]
    assert second["task_id"] != first["task_id"]
    assert asyncio.run(executor.run_once())

    retry_url = f"{RESULTS}/{first['result_id']}/retry"
    payload = {"request_id": str(uuid4()), "task_id": first["task_id"], "attempt_no": 1}
    response = env.client.post(retry_url, json=payload)
    assert response.status_code == 202, response.text
    retry = response.json()["data"]
    assert retry["task_id"] == first["task_id"]
    assert retry["attempt_no"] == 2
    assert retry["result_id"] not in {first["result_id"], second["result_id"]}

    assert env.client.post(retry_url, json=payload).json()["data"]["result_id"] == retry["result_id"]
    stale = env.client.post(retry_url, json={**payload, "request_id": str(uuid4())})
    assert stale.status_code == 409, stale.text
    old = env.client.get(f"{RESULTS}/requests/{first['request_id']}").json()["data"]
    assert old["result_id"] == first["result_id"]
    assert old["latest_result_id"] == retry["result_id"]
    assert old["task_status"] == "FAILED"
    task = env.client.get(f"/api/tasks/{first['task_id']}").json()["data"]
    assert task["current_attempt_no"] == 2
    assert task["target"]["request_id"] == retry["request_id"]
    assert [attempt["status"] for attempt in task["attempts"]] == ["PROCESSING", "FAILED"]


def test_removing_one_failed_task_retires_its_aliases_and_retry_but_keeps_shared_job_reference(inference_env):
    env = inference_env
    inputs = {"image_id": env.image_id, "model_id": register(env)["model_id"]}
    first_id = "ffffffff-ffff-4fff-8fff-ffffffffffff"
    alias_id = "00000000-0000-4000-8000-000000000000"
    first = env.client.post(RESULTS, json={**inputs, "request_id": first_id}).json()["data"]
    alias = env.client.post(RESULTS, json={**inputs, "request_id": alias_id}).json()["data"]
    assert alias["task_id"] == first["task_id"]
    assert alias["request_id"] == alias_id and alias["latest_request_id"] == first_id
    task = env.client.get(f"/api/tasks/{first['task_id']}").json()["data"]
    assert task["target"]["request_id"] == first_id
    containers = Containers()
    containers.failure = "INVALID_OUTPUT"
    executor = worker(env, containers)
    assert asyncio.run(executor.run_once())
    second = env.client.post(RESULTS, json={**inputs, "request_id": str(uuid4())}).json()["data"]
    retry_url = f"{RESULTS}/{first['result_id']}/retry"
    retry_payload = {"request_id": str(uuid4()), "task_id": first["task_id"], "attempt_no": 1}
    retry = env.client.post(retry_url, json=retry_payload).json()["data"]
    assert retry["result_id"] == second["result_id"]
    assert retry["task_id"] != second["task_id"]
    assert asyncio.run(executor.run_once())
    assert not asyncio.run(executor.run_once())

    messages = env.client.get("/api/notifications").json()["data"]["items"]
    assert len(messages) == 3
    path = f"/api/tasks/{first['task_id']}"
    first_message = min(messages, key=lambda item: item["id"])
    opened = env.client.post(f"/api/notifications/{first_message['id']}/open").json()["data"]
    assert opened["target"] == {"status": "available", "task_id": first["task_id"], "request_id": retry["request_id"]}
    preview = env.client.post(f"{path}/removal-preview").json()["data"]
    assert env.client.post(f"{path}/remove", json={"confirmation_token": preview["confirmation_token"]}).status_code == 200
    for removed in (first, alias, retry):
        missing = env.client.get(f"{RESULTS}/requests/{removed['request_id']}")
        assert missing.status_code == 409, missing.text
        assert missing.json()["data"]["error_code"] == "IDENTIFICATION_REQUEST_DELETED"
    for removed in (first, alias):
        late = env.client.post(RESULTS, json={**inputs, "image_id": env.image_id + 10, "request_id": removed["request_id"]})
        assert late.status_code == 409, late.text
        assert late.json()["data"]["error_code"] == "IDENTIFICATION_REQUEST_DELETED"
    assert env.client.post(retry_url, json=retry_payload).json()["data"]["error_code"] == "IDENTIFICATION_REQUEST_DELETED"
    kept = env.client.get(f"{RESULTS}/requests/{second['request_id']}")
    assert kept.status_code == 200, kept.text
    assert kept.json()["data"]["task_id"] == second["task_id"]
    opened = env.client.post(f"/api/notifications/{first_message['id']}/open").json()["data"]
    assert opened["target"]["status"] == "deleted"


@pytest.mark.parametrize("replaced_image", [False, True])
def test_only_recorded_temporary_rejection_can_be_resubmitted_after_cleanup(inference_env, replaced_image):
    env = inference_env
    model = register(env)
    inputs = {"image_id": env.image_id, "model_id": model["model_id"]}
    original = env.client.post(RESULTS, json=inputs).json()["data"]["result_id"]
    containers = Containers()
    containers.failure = "NONZERO_EXIT"
    executor = worker(env, containers)
    assert asyncio.run(executor.run_once())
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE inference_jobs SET finished_at=NULL, version_id=%s WHERE result_id=%s", (model["version_id"], original))
    request_id = str(uuid4())
    payload = {**inputs, "request_id": request_id}
    response = env.client.post(RESULTS, json=payload)
    assert response.status_code == 409, response.text
    rejected = response.json()["data"]
    assert rejected["error_code"] == "IDENTIFICATION_REQUEST_NOT_ACCEPTED"
    assert rejected["resubmission_allowed"] is False
    status_url = f"{RESULTS}/requests/{request_id}"
    assert env.client.get(status_url).json()["data"] == rejected
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE inference_jobs SET finished_at=now(), version_id=NULL WHERE result_id=%s", (original,))
    if replaced_image:
        with rasterio.open(env.source, "r+") as image:
            pixels = image.read(1)
            pixels[0, 0] += 1
            image.write(pixels, 1)
        rejected = env.client.get(status_url).json()["data"]
        assert rejected["error_code"] == "INPUT_VERSION_UNAVAILABLE"
        assert rejected["resubmission_allowed"] is False
        posted = env.client.post(RESULTS, json=payload).json()["data"]
        assert posted["error_code"] == rejected["error_code"]
        assert posted["resubmission_allowed"] is False
        return
    confirmed = env.client.get(status_url)
    assert confirmed.status_code == 409, confirmed.text
    assert confirmed.json()["data"]["resubmission_allowed"] is True
    accepted = env.client.post(RESULTS, json=payload)
    assert accepted.status_code == 202, accepted.text
    assert env.client.get(status_url).json()["data"]["result_id"] == accepted.json()["data"]["result_id"]
    assert env.client.post(RESULTS, json=payload).json()["data"]["result_id"] != original


@pytest.mark.parametrize("change", ["retained", "offline", "image"])
def test_original_receipt_survives_switch_and_retry_verifies_original_inputs(inference_env, change):
    env = inference_env
    model = register(env)
    model_id, original_version = model["model_id"], model["version_id"]
    payload = {
        "request_id": str(uuid4()), "image_id": env.image_id, "model_id": model_id,
        "selected_model_version_id": original_version, "selected_model_version": "1.0.0",
    }
    first = env.client.post(RESULTS, json=payload).json()["data"]
    containers = Containers()
    containers.failure = "NONZERO_EXIT"
    assert asyncio.run(worker(env, containers).run_once())
    upgrade = env.client.post("/api/models/upload", data={"model_id": model_id}, files={
        "file": ("v2.zip", gpu_package(version="2.0.0"), "application/zip"),
    })
    assert upgrade.status_code == 200, upgrade.text
    new_version = upgrade.json()["data"]["version_id"]
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE id=%s", (GPU_IMAGE, new_version))
    assert env.client.post(f"/api/models/{model_id}/versions/{new_version}/production").status_code == 200

    if change == "offline":
        with env.connection.cursor() as cursor:
            cursor.execute("UPDATE system_model_versions SET status='OFFLINE' WHERE id=%s", (original_version,))
    if change == "image":
        with rasterio.open(env.source, "r+") as image:
            pixels = image.read(1)
            pixels[0, 0] += 1
            image.write(pixels, 1)

    status_url = f"{RESULTS}/requests/{payload['request_id']}"
    replay = env.client.post(RESULTS, json=payload).json()["data"]
    assert replay["result_id"] == first["result_id"]
    assert replay["source"]["model"]["version_id"] == original_version
    assert replay["model"]["status"] == ("OFFLINE" if change == "offline" else "RETAINED")
    assert replay["current_model"]["version_id"] == new_version
    assert replay["retryable"] is (change == "retained")
    owner = env.user.id
    switch_owner(env)
    assert env.client.get(status_url).json()["data"]["error_code"] == "IDENTIFICATION_REQUEST_UNKNOWN"
    env.user.id = owner

    retry_payload = {
        "request_id": str(uuid4()), "task_id": first["task_id"], "attempt_no": 1,
    }
    retry_url = f"{RESULTS}/{first['result_id']}/retry"
    retried = env.client.post(retry_url, json=retry_payload)
    if change == "retained":
        assert retried.status_code == 202, retried.text
        assert retried.json()["data"]["source"]["model"]["version_id"] == original_version
    else:
        assert retried.status_code == 409, retried.text
        assert retried.json()["data"]["error_code"] == ("MODEL_VERSION_OFFLINE" if change == "offline" else "INPUT_VERSION_UNAVAILABLE")
        rejection = env.client.get(f"{RESULTS}/requests/{retry_payload['request_id']}")
        assert rejection.status_code == 409, rejection.text
        assert rejection.json()["data"] == retried.json()["data"]

    new_task = env.client.post(RESULTS, json={**payload, "request_id": str(uuid4())}).json()["data"]
    assert new_task["task_id"] != first["task_id"]
    assert new_task["selected_model_version_id"] == original_version
    assert new_task["source"]["model"]["version_id"] == new_version


def test_single_period_joins_work_started_by_comparison_and_emits_one_owned_outcome(inference_env, monkeypatch):
    from services.change import submissions

    env = inference_env
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *_args: None)
    images = pair(env)
    model_id = register(env)["model_id"]
    comparison = env.client.post("/api/change-results", json={**images, "model_id": model_id, "request_id": str(uuid4())})
    assert comparison.status_code == 202, comparison.text
    inputs = {"image_id": images["before_image_id"], "model_id": model_id}
    receipt = env.client.post(RESULTS, json={**inputs, "request_id": str(uuid4())}).json()["data"]
    jobs = Containers()
    executor = worker(env, jobs)
    assert asyncio.run(executor.run_once())
    assert asyncio.run(executor.run_once())
    assert not asyncio.run(executor.run_once())
    assert len(jobs.used_devices) == 2
    saved = env.client.get(f"{RESULTS}/requests/{receipt['request_id']}").json()["data"]
    assert saved["result_id"] == receipt["result_id"] and saved["task_status"] == "SUCCEEDED"
    messages = env.client.get("/api/notifications").json()["data"]["items"]
    assert [item["operation_type"] for item in messages] == ["identification"]


@pytest.mark.parametrize("share_failed_result", [True, False])
def test_deleting_a_successful_retry_retires_its_whole_task_and_preserves_other_tasks(inference_env, share_failed_result):
    env = inference_env
    with rasterio.open(env.source, "r+") as image:
        image.crs = "EPSG:32651"
    inputs = {"image_id": env.image_id, "model_id": register(env)["model_id"]}
    prior = env.client.post(RESULTS, json={**inputs, "request_id": str(uuid4())}).json()["data"]
    containers = Containers()
    containers.failure = "NONZERO_EXIT"
    executor = worker(env, containers)
    assert asyncio.run(executor.run_once())

    first_payload = {**inputs, "request_id": str(uuid4())}
    first = env.client.post(RESULTS, json=first_payload).json()["data"]
    alias_payload = {**inputs, "request_id": str(uuid4())}
    alias = env.client.post(RESULTS, json=alias_payload).json()["data"]
    assert first["result_id"] == alias["result_id"]
    other = prior
    if share_failed_result:
        other = env.client.post(f"{RESULTS}/{prior['result_id']}/retry", json={
            "request_id": str(uuid4()), "task_id": prior["task_id"], "attempt_no": 1,
        }).json()["data"]
        assert other["result_id"] == first["result_id"]
    assert first["task_id"] != other["task_id"]
    assert asyncio.run(executor.run_once())

    retry_url = f"{RESULTS}/{first['result_id']}/retry"
    retry_payload = {"request_id": str(uuid4()), "task_id": first["task_id"], "attempt_no": 1}
    retry = env.client.post(retry_url, json=retry_payload).json()["data"]
    containers.failure = None
    assert asyncio.run(executor.run_once())
    selected = env.client.post(f"{RESULTS}/history/delete-preview", json={"result_ids": [retry["result_id"]]})
    assert selected.status_code == 200, selected.text
    token = selected.json()["data"]["confirmation_token"]
    deleted = env.client.post(f"{RESULTS}/history/delete-confirm", json={"confirmation_token": token})
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["data"]["deleted_ids"] == [retry["result_id"]]

    for path, payload in ((RESULTS, first_payload), (RESULTS, alias_payload), (retry_url, retry_payload)):
        for response in (env.client.get(f"{RESULTS}/requests/{payload['request_id']}"), env.client.post(path, json=payload)):
            assert response.status_code == 409, response.text
            assert response.json()["data"]["error_code"] == "IDENTIFICATION_REQUEST_DELETED"
    kept = env.client.get(f"{RESULTS}/requests/{other['request_id']}")
    assert kept.status_code == 200, kept.text
    assert kept.json()["data"]["task_id"] == prior["task_id"]
    assert kept.json()["data"]["result_id"] == other["result_id"]
    assert env.client.get(f"{RESULTS}/{first['result_id']}").status_code == (200 if share_failed_result else 404)
    messages = env.client.get("/api/notifications").json()["data"]["items"]
    assert len(messages) == (4 if share_failed_result else 3)
    targets = [env.client.post(f"/api/notifications/{item['id']}/open").json()["data"]["target"] for item in messages]
    assert sum(target["status"] == "deleted" for target in targets) == 2
    assert all(target["task_id"] == prior["task_id"] for target in targets if target["status"] == "available")


@pytest.mark.parametrize("switches", [1, 2])
def test_new_numbered_submit_reprepares_once_if_an_available_version_changes_before_lock(inference_env, monkeypatch, switches):
    from services.identification import admission

    env = inference_env
    model = register(env)
    model_id = model["model_id"]
    new_versions = []
    for index in range(2, switches + 2):
        upgrade = env.client.post("/api/models/upload", data={"model_id": model_id}, files={
            "file": ("upgrade.zip", gpu_package(version=f"{index}.0.0"), "application/zip"),
        })
        assert upgrade.status_code == 200, upgrade.text
        new_version = upgrade.json()["data"]["version_id"]
        new_versions.append(new_version)
        with env.connection.cursor() as cursor:
            cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE id=%s", (GPU_IMAGE, new_version))
    barriers = [(Event(), Event()) for _ in new_versions]
    prepare = admission.prepare_classifications
    prepared_versions = []

    async def pause_first_preparation(*args, **kwargs):
        result = await prepare(*args, **kwargs)
        prepared_versions.append(result.version_id)
        if len(prepared_versions) <= len(barriers):
            ready, finish = barriers[len(prepared_versions) - 1]
            ready.set()
            assert await asyncio.to_thread(finish.wait, 8)
        return result

    monkeypatch.setattr(admission, "prepare_classifications", pause_first_preparation)
    payload = {
        "request_id": str(uuid4()), "image_id": env.image_id, "model_id": model_id,
        "selected_model_version_id": model["version_id"], "selected_model_version": "1.0.0",
    }
    with ThreadPoolExecutor(max_workers=1) as pool:
        submission = pool.submit(env.client.post, RESULTS, json=payload)
        try:
            for new_version, (ready, finish) in zip(new_versions, barriers, strict=True):
                assert ready.wait(8)
                switched = env.client.post(f"/api/models/{model_id}/versions/{new_version}/production")
                assert switched.status_code == 200, switched.text
                finish.set()
        finally:
            for _, finish in barriers:
                finish.set()
        accepted = submission.result(timeout=8)
    assert prepared_versions == [model["version_id"], new_versions[0]]
    if switches == 2:
        assert accepted.status_code == 409, accepted.text
        data = accepted.json()["data"]
        assert data["error_code"] == "INPUT_VERSION_UNAVAILABLE" and data["resubmission_allowed"] is False
        assert env.client.get(f"{RESULTS}/requests/{payload['request_id']}").json()["data"] == data
        assert env.client.get("/api/tasks").json()["data"]["items"] == []
        return
    assert accepted.status_code == 202, accepted.text
    data = accepted.json()["data"]
    assert data["selected_model_version_id"] == model["version_id"]
    assert data["source"]["model"]["version_id"] == new_versions[0]


def test_lost_permanent_rejection_is_found_by_number_and_same_number_stays_rejected(inference_env):
    env = inference_env
    selected_version, actual_version = uuid4().hex, uuid4().hex
    payload = {"request_id": str(uuid4()), "image_id": env.image_id, "model_id": register(env)["model_id"],
               "image_content_version": selected_version}
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE images SET content_version=%s WHERE id=%s", (actual_version, env.image_id))
    rejected = env.client.post(RESULTS, json=payload)
    assert rejected.status_code == 409, rejected.text
    status_url = f"{RESULTS}/requests/{payload['request_id']}"
    status = env.client.get(status_url)
    assert status.status_code == 409, status.text
    assert status.json()["data"]["error_code"] == "INPUT_CONTENT_CHANGED"
    assert status.json()["data"]["resubmission_allowed"] is False
    assert status.json()["data"] == rejected.json()["data"]
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE images SET content_version=%s WHERE id=%s", (selected_version, env.image_id))
    assert env.client.post(RESULTS, json=payload).json()["data"] == status.json()["data"]
    fixed = env.client.post(RESULTS, json={**payload, "request_id": str(uuid4())})
    assert fixed.status_code == 202, fixed.text
    owner = env.user.id
    switch_owner(env)
    assert env.client.get(status_url).json()["data"]["error_code"] == "IDENTIFICATION_REQUEST_UNKNOWN"
    env.user.id = owner
