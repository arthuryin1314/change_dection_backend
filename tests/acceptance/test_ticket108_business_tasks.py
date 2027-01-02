"""Reconcile task messages through existing HTTP and Worker entry points."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from time import monotonic, sleep
from uuid import uuid4

import pytest
import rasterio

from tests.acceptance.ticket108_business_evidence import INBOX, data, inbox, print_entry
from tests.support.binary_change import BinaryContainers, consumer, pair, register_binary
from tests.support.inference import Containers, register, worker
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS
KINDS = ("identification", "classification_change", "binary_change")


def wait_for_status(env, task_url, expected):
    until = monotonic() + 10
    while True:
        task = data(env.client.get(task_url))
        if task["status"] == expected:
            return task
        assert monotonic() < until, task
        sleep(0.03)


@pytest.fixture(params=KINDS)
def workflow(inference_env, monkeypatch, request):
    from services.change import orchestration, submissions

    env, kind = inference_env, request.param
    scheduled = []
    if kind == "identification":
        endpoint = "/api/identification-results"
        with rasterio.open(env.source, "r+") as source:
            source.crs = "EPSG:3857"
        payload = {"image_id": env.image_id, "model_id": register(env)["model_id"]}
        runtime = Containers()
        runner = worker(env, runtime)
    elif kind == "classification_change":
        endpoint = "/api/change-results"
        monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: scheduled.append(args))
        monkeypatch.setattr(orchestration, "AsyncSessionLocal", env.sessions)
        with rasterio.open(env.source, "r+") as source:
            source.crs = "EPSG:3857"
        payload = {**pair(env), "model_id": register(env)["model_id"]}
        runtime = Containers()
        runner = worker(env, runtime)
    else:
        endpoint = "/api/binary-change-tasks"
        payload = {**pair(env), "model_id": register_binary(env)["model_id"]}
        runtime = BinaryContainers()
        runner = consumer(env, runtime)
    return env, kind, endpoint, payload, runtime, runner, scheduled


def finish(runner, scheduled):
    from services.change.orchestration import run_change_orchestration

    while asyncio.run(runner.run_once()):
        pass
    for args in scheduled:
        asyncio.run(run_change_orchestration(*args))
    scheduled.clear()


@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
@pytest.mark.parametrize("previous", ["failed-then-new", "failed-then-retry", "cancelled", "stopped"])
def test_numbered_task_keeps_its_notification_after_recovery_and_replay(workflow, previous):
    env, kind, endpoint, payload, runtime, runner, scheduled = workflow
    first_request = str(uuid4())
    original_payload = {**payload, "request_id": first_request}
    original = data(env.client.post(endpoint, json=original_payload), 202)
    task_field = "personal_task_id" if kind == "binary_change" else "task_id"
    first_task = original[task_field]
    first_url = f"/api/tasks/{first_task}"
    admission = inbox(env)
    assert admission == ([], 0)

    if previous.startswith("failed"):
        runtime.failure = "TIMEOUT"
        assert asyncio.run(runner.run_once())
        runtime.failure = None
        finish(runner, scheduled)
        old_status, old_outcome = "FAILED", "failed"
    elif previous == "cancelled":
        data(env.client.post(f"{first_url}/cancel", json={"expected_attempt_no": 1}))
        finish(runner, scheduled)
        old_status, old_outcome = "CANCELLED", "cancelled"
    else:
        runtime.release.clear()
        with ThreadPoolExecutor() as executor:
            execution = executor.submit(lambda: asyncio.run(runner.run_once()))
            try:
                assert runtime.started.wait(10)
                stopped = data(env.client.post(f"{first_url}/stop", json={"expected_attempt_no": 1}))
                assert stopped["status"] == "STOPPING"
                stopping = inbox(env)
                print_entry(env, previous, kind, first_task, first_request, admission, stopping, 0, state="STOPPING")
            finally:
                runtime.release.set()
            assert execution.result(timeout=20)
        old_status, old_outcome = "STOPPED", "stopped"

    wait_for_status(env, first_url, old_status)
    first_terminal = inbox(env)
    (old,), _ = first_terminal
    assert (old["operation_type"], old["outcome"]) == (kind, old_outcome)
    if previous.startswith("failed"):
        assert "超时" in (old["reason"] or "")
        if kind == "classification_change":
            assert "期：地物识别超时" in old["reason"]
            assert "请查看两期分类进度" not in old["reason"]

    second_request = str(uuid4())
    is_retry = previous == "failed-then-retry"
    if not is_retry:
        next_endpoint = endpoint
        second_payload = {**payload, "request_id": second_request}
    elif kind == "identification":
        next_endpoint = f"{endpoint}/{original['result_id']}/retry"
        second_payload = {"request_id": second_request, "task_id": first_task, "attempt_no": original["attempt_no"]}
    elif kind == "classification_change":
        next_endpoint = f"{endpoint}/{first_request}/retry"
        second_payload = {"request_id": second_request}
    else:
        next_endpoint = f"{endpoint}/{original['task_id']}/retry"
        second_payload = {"request_id": second_request, "personal_task_id": first_task, "expected_attempt_no": 1}

    next_task = data(env.client.post(next_endpoint, json=second_payload), 202)
    second_task = next_task[task_field]
    assert (first_task == second_task) is is_retry
    assert inbox(env) == first_terminal
    finish(runner, scheduled)
    wait_for_status(env, f"/api/tasks/{second_task}", "SUCCEEDED")
    final = inbox(env)
    (success, original_notice), _ = final
    assert (success["operation_type"], success["outcome"]) == (kind, "success")
    assert original_notice == old

    old_opened = data(env.client.post(f"{INBOX}/{old['id']}/open"))
    new_opened = data(env.client.post(f"{INBOX}/{success['id']}/open"))
    assert old_opened["item"]["reason"] == old["reason"]
    assert old_opened["target"]["task_id"] == first_task
    assert new_opened["target"]["task_id"] == second_task
    assert (old_opened["unread_count"], new_opened["unread_count"]) == (1, 0)
    current_old = data(env.client.get(first_url))
    assert current_old["status"] == ("SUCCEEDED" if is_retry else old_status)
    if is_retry and kind == "identification":
        assert old_opened["target"]["request_id"] == second_request

    before_replay = inbox(env)
    first_replay = data(env.client.post(endpoint, json=original_payload), 200, 202)
    second_replay = data(env.client.post(next_endpoint, json=second_payload), 200, 202)
    assert first_replay[task_field] == first_task
    assert second_replay[task_field] == second_task
    after_replay = inbox(env)
    assert after_replay == before_replay
    assert "受控容器失败" not in str(old_opened["item"])
    print_entry(env, previous, kind, first_task, first_request, admission, first_terminal, 1,
                target=old_opened["target"], state=old_status, current_state=current_old["status"])
    print_entry(env, previous, kind, second_task, second_request, first_terminal, final, 1,
                target=new_opened["target"], state="SUCCEEDED")
    print_entry(env, f"{previous}-replay", kind, first_task, first_request, before_replay, after_replay, 0,
                replayed_request_ids=[first_request, second_request])

    if not is_retry:
        preview = data(env.client.post(f"{first_url}/removal-preview"))
        data(env.client.post(f"{first_url}/remove", json={"confirmation_token": preview["confirmation_token"]}))
        replay = env.client.post(endpoint, json=original_payload)
        if kind == "identification":
            assert data(replay, 409)["error_code"] == "IDENTIFICATION_REQUEST_DELETED"
        else:
            assert replay.status_code == 410, replay.text
        removed = data(env.client.post(f"{INBOX}/{old['id']}/open"))
        assert removed["target"]["status"] == "deleted"
        assert "task_id" not in removed["target"]
        assert removed["item"]["reason"] == old["reason"]
        assert data(env.client.get(f"/api/tasks/{second_task}"))["status"] == "SUCCEEDED"
        print_entry(env, f"{previous}-removed", kind, first_task, first_request, after_replay, inbox(env), 0,
                    replay_status=replay.status_code, old_message_id=old["id"], old_message_target=removed["target"])
