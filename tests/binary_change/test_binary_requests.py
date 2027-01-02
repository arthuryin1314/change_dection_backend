import asyncio
from concurrent.futures import ThreadPoolExecutor
from uuid import uuid4

import pytest
from sqlalchemy import event

from model_worker.runtime import RuntimeFailure
from tests.binary_change.test_binary_change_tasks import (
    _confirm_deletion, _deletion_preview, concurrent_submissions, result, status,
)
from tests.support.binary_change import BinaryContainers, TASKS, consumer, pair, register_binary, submit
from tests.support.inference import switch_owner
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


def test_overlapping_submissions_keep_one_owner_scoped_receipt(inference_env):
    env = inference_env
    request_id = str(uuid4())
    lookup = f"{TASKS}/requests/{request_id}"
    body = {**pair(env), "model_id": register_binary(env)["model_id"], "request_id": request_id}

    unknown = env.client.get(lookup)
    assert unknown.status_code == 404, unknown.text
    assert unknown.json()["data"]["error_code"] == "BINARY_REQUEST_UNKNOWN"

    first, second = concurrent_submissions(env, body)
    assert first["task_id"] == second["task_id"]
    engine = env.sessions.kw["bind"].sync_engine
    statements = []

    def collect(_connection, _cursor, statement, *_):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", collect)
    try:
        restored = env.client.get(lookup)
    finally:
        event.remove(engine, "before_cursor_execute", collect)
    assert restored.status_code == 200, restored.text
    receipt = restored.json()["data"]
    assert receipt["request_id"] == request_id
    assert receipt["task_id"] == first["task_id"]
    assert receipt["personal_task_id"] == first["personal_task_id"]
    assert receipt["source"]["before"]["id"] == body["before_image_id"]
    assert receipt["status"] == "QUEUED" and receipt["attempt_no"] == 1
    assert [attempt["status"] for attempt in receipt["attempts"]] == ["PROCESSING"]
    assert receipt["history_succeeded"] is False
    assert len(statements) <= 5, "按号找回排队二值任务的数据库往返超出预算"

    reversed_body = {**body, "before_image_id": body["after_image_id"], "after_image_id": body["before_image_id"]}
    conflict = env.client.post(TASKS, json=reversed_body)
    assert conflict.status_code == 409, conflict.text
    assert conflict.json()["data"]["error_code"] == "REQUEST_ID_CONFLICT"

    switch_owner(env)
    unavailable = env.client.get(lookup)
    assert unavailable.status_code == 404, unavailable.text
    assert unavailable.json()["data"]["error_code"] == "BINARY_REQUEST_UNKNOWN"


def test_ordinary_new_task_preserves_identical_failure_and_explicit_retry_uses_retained_version(inference_env):
    env = inference_env
    first_version = register_binary(env)
    second_version = register_binary(env, model_id=first_version["model_id"], version="2.0.0", threshold=0.7, weight=b"second")
    sources = {**pair(env), "model_id": first_version["model_id"]}
    first_number = str(uuid4())
    first = submit(env, {**sources, "request_id": first_number})
    runtime = BinaryContainers()
    runtime.failure = "TIMEOUT"
    worker = consumer(env, runtime)
    assert asyncio.run(worker.run_once())

    another = submit(env, {**sources, "request_id": str(uuid4())})
    assert another["task_id"] != first["task_id"]
    assert another["personal_task_id"] != first["personal_task_id"]
    assert asyncio.run(worker.run_once())
    first_failed = env.client.get(f"{TASKS}/requests/{first_number}").json()["data"]
    assert first_failed["status"] == "TIMEOUT"

    switched = env.client.post(f'/api/models/{sources["model_id"]}/versions/{second_version["version_id"]}/production')
    assert switched.status_code == 200, switched.text
    earlier_in_queue = submit(env, {
        **sources, "before_image_id": sources["after_image_id"], "after_image_id": sources["before_image_id"],
    })
    retry = env.client.post(f'{TASKS}/{first["task_id"]}/retry', json={
        "request_id": str(uuid4()), "personal_task_id": first["personal_task_id"], "expected_attempt_no": 1,
    })
    assert retry.status_code == 202, retry.text
    accepted = retry.json()["data"]
    assert accepted["task_id"] == first["task_id"]
    assert accepted["personal_task_id"] == first["personal_task_id"]
    assert accepted["source"]["model"]["threshold"] == 0.25
    assert accepted["original_version_status"] == "RETAINED"
    first_attempt, retry_attempt = accepted["attempts"]
    assert first_attempt["failure"] == first_failed["failure"]
    assert first_attempt["finished_at"] == first_failed["finished_at"]
    assert retry_attempt["status"] == "PROCESSING"

    new_version = submit(env, {**sources, "request_id": str(uuid4()), "selected_version_id": first_version["version_id"]})
    assert new_version["source"]["model"]["version_id"] == second_version["version_id"]
    assert new_version["source"]["model"]["threshold"] == 0.7
    assert new_version["selected_version_id"] == first_version["version_id"]

    runtime.failure = None
    assert asyncio.run(worker.run_once())
    assert env.client.get(f'{TASKS}/{earlier_in_queue["task_id"]}').json()["data"]["status"] == "SUCCEEDED"
    assert env.client.get(f'{TASKS}/{first["task_id"]}').json()["data"]["status"] == "QUEUED"
    assert asyncio.run(worker.run_once())
    assert runtime.observed[-1][:2] == (b"first", 0.25)

    offline = env.client.post(f'/api/models/{sources["model_id"]}/versions/{first_version["version_id"]}/offline')
    assert offline.status_code == 200, offline.text
    denied = env.client.post(f'{TASKS}/{another["task_id"]}/retry', json={
        "request_id": str(uuid4()), "personal_task_id": another["personal_task_id"], "expected_attempt_no": 1,
    })
    assert denied.status_code == 409, denied.text
    assert denied.json()["data"]["error_code"] == "MODEL_VERSION_OFFLINE"


def test_retry_of_shared_failure_does_not_requeue_the_other_personal_task(inference_env):
    env = inference_env
    body = {**pair(env), "model_id": register_binary(env)["model_id"]}
    first_id, second_id = str(uuid4()), str(uuid4())
    first = submit(env, {**body, "request_id": first_id})
    runtime = BinaryContainers()
    runtime.failure = "TIMEOUT"
    worker = consumer(env, runtime)
    assert asyncio.run(worker.run_once())
    second = submit(env, {**body, "request_id": second_id})

    def retry(task, attempt):
        return env.client.post(f'{TASKS}/{task["task_id"]}/retry', json={
            "request_id": str(uuid4()), "personal_task_id": first["personal_task_id"], "expected_attempt_no": attempt,
        })

    shared = retry(first, 1)
    assert shared.status_code == 202, shared.text
    shared_data = shared.json()["data"]
    assert shared_data["task_id"] == second["task_id"]
    assert shared_data["personal_task_id"] == first["personal_task_id"]
    assert asyncio.run(worker.run_once())

    queued = retry(shared_data, 2)
    assert queued.status_code == 202, queued.text
    newest = queued.json()["data"]
    assert newest["task_id"] != second["task_id"]
    assert newest["personal_task_id"] == first["personal_task_id"]
    second_current = env.client.get(f"{TASKS}/requests/{second_id}").json()["data"]
    assert second_current["status"] == "TIMEOUT"
    assert second_current["attempt_no"] == 1
    first_current = env.client.get(f"{TASKS}/requests/{first_id}").json()["data"]
    assert first_current["task_id"] == newest["task_id"]
    assert [attempt["status"] for attempt in first_current["attempts"]] == ["TIMEOUT", "TIMEOUT", "PROCESSING"]


def test_only_a_recorded_temporary_rejection_allows_numbered_resubmission(inference_env):
    env = inference_env
    body = {**pair(env), "model_id": register_binary(env)["model_id"]}
    first = submit(env, {**body, "request_id": str(uuid4())})
    runtime = BinaryContainers()
    runtime.failure, runtime.fail_cleanup = "TIMEOUT", True
    worker = consumer(env, runtime)
    with pytest.raises(RuntimeFailure, match="清理"):
        asyncio.run(worker.run_once())

    number = str(uuid4())
    delayed = {**body, "request_id": number}
    lookup = f"{TASKS}/requests/{number}"
    response = env.client.post(TASKS, json=delayed)
    assert response.status_code == 409, response.text
    assert response.json()["data"]["error_code"] == "BINARY_REQUEST_NOT_ACCEPTED"
    assert env.client.get(lookup).json()["data"]["resubmission_allowed"] is False

    runtime.fail_cleanup = False
    asyncio.run(worker.recover())
    ready = env.client.get(lookup)
    assert ready.status_code == 409, ready.text
    assert ready.json()["data"]["resubmission_allowed"] is True
    first_copy, second_copy = concurrent_submissions(env, delayed)
    assert first_copy["task_id"] != first["task_id"]
    assert first_copy["task_id"] == second_copy["task_id"]


@pytest.mark.parametrize(("stage", "damage"), [("running", "missing"), ("completed", "corrupt")])
def test_duplicate_submission_prefers_a_usable_matching_task_over_damaged_history(inference_env, stage, damage):
    env = inference_env
    body = {**pair(env), "model_id": register_binary(env)["model_id"]}
    original = submit(env, {**body, "request_id": str(uuid4())})
    runtime = BinaryContainers()
    runtime.failure = "TIMEOUT"
    worker = consumer(env, runtime)
    assert asyncio.run(worker.run_once())

    older_receipt = str(uuid4())
    older_history = submit(env, {**body, "request_id": older_receipt})
    older_id = older_history["task_id"]
    runtime.failure = None
    assert asyncio.run(worker.run_once())
    damaged_raster = env.binary_root / older_id / "binary.tif"
    if damage == "missing":
        damaged_raster.unlink()
    else:
        damaged_raster.write_bytes(b"damaged binary raster")

    retry = env.client.post(f'{TASKS}/{original["task_id"]}/retry', json={
        "request_id": str(uuid4()), "personal_task_id": original["personal_task_id"], "expected_attempt_no": 1,
    })
    assert retry.status_code == 202, retry.text
    retried_id = retry.json()["data"]["task_id"]
    assert retried_id == original["task_id"]

    merged_number = str(uuid4())
    repeated = {**body, "request_id": merged_number}
    if stage == "running":
        runtime.started.clear()
        runtime.release.clear()
        with ThreadPoolExecutor(max_workers=1) as executor:
            running = executor.submit(asyncio.run, worker.run_once())
            try:
                assert runtime.started.wait(10)
                reused = submit(env, repeated)
                assert reused["status"] == "RUNNING"
                assert reused["task_id"] == retried_id
            finally:
                runtime.release.set()
            assert running.result(timeout=10)
    else:
        assert asyncio.run(worker.run_once())
        reused = submit(env, repeated, 200)
        assert reused["task_id"] == retried_id

    older_lookup = f"{TASKS}/requests/{older_receipt}"
    newer_lookup = f"{TASKS}/requests/{merged_number}"
    assert env.client.get(older_lookup).json()["data"]["task_id"] == older_id
    assert result(env, older_id)["raster_status"] == damage
    assert result(env, retried_id)["raster_status"] == "available"
    history_id = f"binary:{older_id}"
    assert _confirm_deletion(env, _deletion_preview(env, history_id))["deleted_ids"] == [history_id]
    assert env.client.get(older_lookup).status_code == 410
    assert env.client.get(newer_lookup).json()["data"]["task_id"] == retried_id
    assert status(env, retried_id)["status"] == "SUCCEEDED"
    assert result(env, retried_id)["raster_status"] == "available"


@pytest.mark.parametrize("native_task_retries_first", [False, True], ids=["merged-first", "native-first"])
def test_old_shared_failure_stays_failed_when_another_task_succeeds(inference_env, native_task_retries_first):
    env = inference_env
    body = {**pair(env), "model_id": register_binary(env)["model_id"]}
    original = submit(env, {**body, "request_id": str(uuid4())})
    runtime = BinaryContainers()
    runtime.failure = "TIMEOUT"
    worker = consumer(env, runtime)
    assert asyncio.run(worker.run_once())

    native_number = str(uuid4())
    native = submit(env, {**body, "request_id": native_number})
    shared_id = native["task_id"]

    def retry(result_id, personal_task_id, attempt_no, number):
        response = env.client.post(f"{TASKS}/{result_id}/retry", json={
            "request_id": number, "personal_task_id": personal_task_id, "expected_attempt_no": attempt_no,
        })
        assert response.status_code == 202, response.text
        return response.json()["data"]

    merged_number = str(uuid4())
    assert retry(original["task_id"], original["personal_task_id"], 1, merged_number)["task_id"] == shared_id
    assert asyncio.run(worker.run_once())

    native_attempt = (native["personal_task_id"], 1, native_number)
    merged_attempt = (original["personal_task_id"], 2, merged_number)
    move_first, move_last = ((native_attempt, merged_attempt) if native_task_retries_first else
                             (merged_attempt, native_attempt))
    next_failure = retry(shared_id, move_first[0], move_first[1], str(uuid4()))
    assert next_failure["task_id"] != shared_id
    assert status(env, shared_id)["personal_task_id"] == move_last[0]
    assert asyncio.run(worker.run_once())

    independent_success = retry(shared_id, move_last[0], move_last[1], str(uuid4()))
    assert independent_success["task_id"] != shared_id
    runtime.failure = None
    assert asyncio.run(worker.run_once())
    earlier_lookup = f"{TASKS}/requests/{move_first[2]}"
    earlier = env.client.get(earlier_lookup).json()["data"]
    assert earlier["request_task_id"] == shared_id
    assert earlier["history_task_id"] is None
    assert earlier["history_succeeded"] is False
    assert earlier["attempts"][move_first[1] - 1]["status"] == "TIMEOUT"

    history_id = f'binary:{independent_success["task_id"]}'
    assert _confirm_deletion(env, _deletion_preview(env, history_id))["deleted_ids"] == [history_id]
    assert env.client.get(earlier_lookup).status_code == 200


def test_saved_raster_stays_downloadable_when_its_model_is_offline_or_damaged(inference_env):
    env = inference_env
    model = register_binary(env)
    task_id = submit(env, {**pair(env), "model_id": model["model_id"]})["task_id"]
    assert asyncio.run(consumer(env, BinaryContainers()).run_once())
    raster_url = f"{TASKS}/{task_id}/result/raster"
    saved = env.client.get(raster_url)
    assert saved.status_code == 200, saved.text

    model_url = f'/api/models/{model["model_id"]}/versions/{model["version_id"]}'
    offline = env.client.post(f"{model_url}/offline")
    assert offline.status_code == 200, offline.text
    assert result(env, task_id)["original_version_status"] == "OFFLINE"
    offline_raster = env.client.get(raster_url)
    assert offline_raster.status_code == 200
    assert offline_raster.content == saved.content

    revived = env.client.post(f"{model_url}/restore")
    assert revived.status_code == 200, revived.text
    assert result(env, task_id)["original_version_status"] == "CURRENT"
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT storage_key, asset_index FROM system_model_versions WHERE id=%s", (model["version_id"],))
        key, assets = cursor.fetchone()
    weight = env.store.asset_path(key, next(asset["sha256"] for asset in assets if asset["kind"] == "weight"))
    weight.write_bytes(b"wrong")

    damaged_model = result(env, task_id)
    assert damaged_model["original_version_status"] == "UNAVAILABLE"
    assert damaged_model["raster_status"] == "available"
    damaged_raster = env.client.get(raster_url)
    assert damaged_raster.status_code == 200
    assert damaged_raster.content == saved.content
