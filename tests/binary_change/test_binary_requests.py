import asyncio
from uuid import uuid4

import pytest

from model_worker.runtime import RuntimeFailure
from tests.binary_change.test_binary_change_tasks import concurrent_submissions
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
    restored = env.client.get(lookup)
    assert restored.status_code == 200, restored.text
    assert restored.json()["data"]["request_id"] == request_id
    assert restored.json()["data"]["task_id"] == first["task_id"]
    assert restored.json()["data"]["source"]["before"]["id"] == body["before_image_id"]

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
