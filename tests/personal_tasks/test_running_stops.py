import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import pytest
import rasterio
from fastapi.testclient import TestClient
from psycopg2.errors import CheckViolation
from sqlalchemy import text

from tests.support.accounts import confirm_account_closure
from tests.support.binary_change import BinaryContainers, TASKS, consumer, pair, register_binary, submit as submit_binary
from tests.support.inference import Containers, register, submit, switch_owner, wait_for_blocked_request, worker


def test_stop_requires_authentication():
    from main import app

    client = TestClient(app)
    try:
        assert client.post("/api/tasks/1/stop", json={"expected_attempt_no": 1}).status_code == 401
    finally:
        client.close()


@pytest.mark.postgres
@pytest.mark.parametrize(("inference_env", "kind"), [
    ("orm", "identification"), ("migration", "identification"), ("orm", "binary"),
], indirect=["inference_env"])
def test_exclusive_task_stays_stopping_until_the_worker_releases_it(inference_env, kind, monkeypatch):
    from services.image import storage
    from services.personal_tasks import stops

    env = inference_env
    monkeypatch.setattr(storage, "IMAGE_DIR", env.source.parent)
    if kind == "identification":
        model = register(env)
        result_id = submit(env, model)
        result_path = f"/api/identification-results/{result_id}"
        runtime = Containers()
        runner = worker(env, runtime)
    else:
        model = register_binary(env)
        result = submit_binary(env, {**pair(env), "model_id": model["model_id"]})
        result_path = f"{TASKS}/{result['task_id']}"
        runtime = BinaryContainers()
        runner = consumer(env, runtime)
    (task,) = env.client.get("/api/tasks").json()["data"]["items"]
    task_path = f"/api/tasks/{task['id']}"
    model_path = f"/api/models/{model['model_id']}"
    assert _image_references(env)[task["id"]] in ("PROCESSING", "QUEUED")
    runtime.release.clear()
    with ThreadPoolExecutor() as executor:
        execution = executor.submit(lambda: asyncio.run(runner.run_once()))
        try:
            assert runtime.started.wait(10)
            assert env.client.get(task_path).json()["data"]["can_stop"] is True
            assert env.client.get(result_path).json()["data"]["can_stop"] is True
            stale = env.client.post(f"{task_path}/stop", json={"expected_attempt_no": 2})
            assert stale.status_code == 409
            confirmation = {"expected_attempt_no": 1}
            if kind == "identification":
                entered, resume = Event(), Event()
                load_attempt = stops.task_crud.get_owned_current_attempt
                account_lock_pid = None

                async def hold_after_account_lock(db, *args):
                    nonlocal account_lock_pid
                    account_lock_pid = await db.scalar(text("SELECT pg_backend_pid()"))
                    entered.set()
                    assert await asyncio.to_thread(resume.wait, 10)
                    return await load_attempt(db, *args)

                with monkeypatch.context() as patch:
                    patch.setattr(stops.task_crud, "get_owned_current_attempt", hold_after_account_lock)
                    stopping = executor.submit(env.client.post, f"{task_path}/stop", json=confirmation)
                    try:
                        assert entered.wait(5)
                        closing = executor.submit(env.client.delete, "/api/users/deleteUser")
                        wait_for_blocked_request(env, account_lock_pid, closing)
                    finally:
                        resume.set()
                    assert stopping.result(timeout=10).status_code == 200
                    assert closing.result(timeout=10).status_code == 409
            requests = [executor.submit(env.client.post, f"{task_path}/stop", json=confirmation) for _ in range(2)]
            for request in requests:
                stopped = request.result(timeout=10)
                assert stopped.status_code == 200, stopped.text
                assert stopped.json()["data"]["status"] == "STOPPING"
            assert env.client.get(result_path).json()["data"]["status"] == "STOPPING"
            assert _image_references(env)[task["id"]] == "STOPPING"
            assert env.client.get("/api/tasks?status=active").json()["data"]["active_count"] == 1
            assert env.client.get("/api/notifications").json()["data"]["items"] == []
            assert env.client.post(f"{task_path}/removal-preview").status_code == 409
            assert env.client.delete("/api/users/deleteUser").status_code == 409
            model_blocked = env.client.delete(model_path)
            assert model_blocked.status_code == 409, model_blocked.text
            model_conflict = model_blocked.json()["data"]
            assert model_conflict["error_code"] == "MODEL_DELETE_REFERENCED"
            (version,) = model_conflict["versions"]
            (account,) = version["accounts"]
            assert account["scope"] == "self"
            record_type = "binary_change_task" if kind == "binary" else "identification_task"
            assert account["records"] == [{"record_type": record_type, "status": "STOPPING", "count": 1}]
        finally:
            runtime.release.set()
        execution.result(timeout=20)

    detail = env.client.get(task_path).json()["data"]
    assert detail["status"] == "STOPPED"
    assert detail["attempts"][0]["status"] == "STOPPED"
    assert detail["stop_confirmed_at"] >= detail["stop_requested_at"]
    assert env.client.get(result_path).json()["data"]["status"] == "STOPPED"
    assert _image_references(env)[task["id"]] == "STOPPED"
    (message,) = env.client.get("/api/notifications").json()["data"]["items"]
    assert message["outcome"] == "stopped"
    opened = env.client.post(f"/api/notifications/{message['id']}/open")
    assert opened.json()["data"]["target"] == {"status": "available", "task_id": task["id"]}
    repeated = env.client.post(f"{task_path}/stop", json=confirmation)
    assert repeated.status_code == 200
    assert repeated.json()["data"]["status"] == "STOPPED"
    assert env.client.post(f"{task_path}/removal-preview").status_code == 200
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE operation_notifications SET target_expires_at=now()-interval '1 minute' WHERE id=%s",
                       (message["id"],))
    expired = env.client.post(f"/api/notifications/{message['id']}/open")
    assert expired.status_code == 200, expired.text
    target = expired.json()["data"]["target"]
    assert target["status"] == "expired" and "task_id" not in target
    assert env.client.delete(model_path).status_code == 200
    assert confirm_account_closure(env.client).status_code == 200


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
@pytest.mark.parametrize("kind", ["identification", "binary"])
def test_committed_inference_wins_against_a_late_stop(inference_env, kind):
    env = inference_env
    if kind == "identification":
        result_path = f"/api/identification-results/{submit(env, register(env))}"
        runner = worker(env, Containers())
    else:
        result = submit_binary(env, {**pair(env), "model_id": register_binary(env)["model_id"]})
        result_path = f"{TASKS}/{result['task_id']}"
        runner = consumer(env, BinaryContainers())
    assert asyncio.run(runner.run_once())
    (task,) = _detail(env, "/api/tasks")["items"]
    response = env.client.post(f"/api/tasks/{task['id']}/stop", json={"expected_attempt_no": 1})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == _detail(env, result_path)["status"] == "SUCCEEDED"
    assert response.json()["data"]["stop_requested_at"] is None
    assert [message["outcome"] for message in _detail(env, "/api/notifications")["items"]] == ["success"]


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["migration"], indirect=True)
def test_stop_migration_preserves_existing_work_and_refuses_to_discard_stop_records(inference_env):
    env = inference_env
    result_id = submit(env, register(env))
    rollback = Path("migrations/rollback/046_running_task_stops.sql").read_text(encoding="utf-8")
    migration = Path("migrations/046_running_task_stops.sql").read_text(encoding="utf-8")
    with env.connection.cursor() as cursor:
        cursor.execute(rollback)
        cursor.execute(migration)
        cursor.execute(migration)
        cursor.execute("SELECT status FROM inference_jobs WHERE result_id=%s", (result_id,))
        assert cursor.fetchone() == ("QUEUED",)
        cursor.execute("""
            SELECT operation.accepted_at = version.created_at
            FROM model_validation_operations operation JOIN system_model_versions version ON version.id=operation.version_id
        """)
        assert cursor.fetchall() == [(True,)]
        cursor.execute("UPDATE personal_task_attempts SET status='STOPPED', finished_at=now() WHERE business_id=%s",
                       (result_id,))
        with pytest.raises(CheckViolation):
            cursor.execute(rollback)
        cursor.execute("ROLLBACK")
        cursor.execute("SELECT status FROM personal_task_attempts WHERE business_id=%s", (result_id,))
        assert cursor.fetchone() == ("STOPPED",)


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_a_stopped_single_task_leaves_a_shared_period_and_can_create_a_new_task(inference_env, monkeypatch):
    from services.change import submissions

    env = inference_env
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *_: None)
    model_id = register(env)["model_id"]
    endpoint = "/api/identification-results"
    payload = {"image_id": env.image_id, "model_id": model_id, "request_id": str(uuid4())}
    first = env.client.post(endpoint, json=payload)
    assert first.status_code == 202, first.text
    original = first.json()["data"]
    original_path = f"{endpoint}/requests/{payload['request_id']}"
    task_path = f"/api/tasks/{original['task_id']}"
    comparison_id = str(uuid4())
    comparison = env.client.post("/api/change-results", json={
        **pair(env), "model_id": model_id, "request_id": comparison_id,
    })
    assert comparison.status_code == 202, comparison.text
    comparison_path = f"/api/change-results/{comparison_id}"
    runtime = Containers()
    runtime.release.clear()
    runner = worker(env, runtime)
    with ThreadPoolExecutor() as executor:
        execution = executor.submit(lambda: asyncio.run(runner.run_once()))
        try:
            assert runtime.started.wait(10)
            response = env.client.post(f"{task_path}/stop", json={"expected_attempt_no": 1})
            assert response.status_code == 200, response.text
            assert (response.json()["data"]["status"], response.json()["data"]["stop_preserves_shared_work"]) == (
                "STOPPED", True,
            )
            assert _detail(env, comparison_path)["periods"]["before"]["task_status"] == "RUNNING"
            renewed = env.client.post(endpoint, json={**payload, "request_id": str(uuid4())})
            assert renewed.status_code == 202, renewed.text
            fresh = renewed.json()["data"]
            assert fresh["task_id"] != original["task_id"] and fresh["result_id"] != original["result_id"]
        finally:
            runtime.release.set()
        assert execution.result(timeout=20)

    assert _detail(env, comparison_path)["periods"]["before"]["result_id"] == original["result_id"]
    assert _detail(env, f"/api/tasks/{fresh['task_id']}")["status"] == "SUCCEEDED"
    assert _detail(env, original_path)["status"] == "STOPPED"
    assert [message["outcome"] for message in _detail(env, "/api/notifications")["items"]] == ["success", "stopped"]
    preview = env.client.post(f"{task_path}/removal-preview")
    assert preview.status_code == 200, preview.text
    data = preview.json()["data"]
    assert [record["id"] for record in data["retained_results"]] == [original["result_id"]]
    assert env.client.post(f"{task_path}/remove", json={"confirmation_token": data["confirmation_token"]}).status_code == 200
    deleted = env.client.get(original_path)
    assert deleted.status_code == 409
    assert deleted.json()["data"]["error_code"] == "IDENTIFICATION_REQUEST_DELETED"
    assert env.client.get(f"{endpoint}/history/{original['result_id']}").status_code == 200
    assert _detail(env, comparison_path)["periods"]["before"]["status"] == "SUCCEEDED"


def _detail(env, path):
    response = env.client.get(path)
    assert response.status_code in (200, 202), response.text
    return response.json()["data"]


def _image_references(env):
    from crud.image.references import list_image_references

    async def references():
        async with env.sessions() as db:
            return {reference.task_id: reference.status for reference in await list_image_references(db, env.image_id)}

    return asyncio.run(references())


def _wait_for_task(env, task_path, status):
    deadline = monotonic() + 10
    while True:
        detail = _detail(env, task_path)
        if detail["status"] == status:
            return detail
        assert monotonic() < deadline, detail
        sleep(0.05)


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
@pytest.mark.parametrize(("first_completed", "second_running", "shared_after"), [
    (False, False, False), (True, False, False), (True, True, False), (True, False, True),
])
def test_stopped_comparison_rebuilds_only_unfinished_periods(
    inference_env, first_completed, second_running, shared_after, monkeypatch,
):
    from services.change import orchestration, submissions

    env = inference_env
    monkeypatch.setattr(orchestration, "AsyncSessionLocal", env.sessions)
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *_: None)
    with rasterio.open(env.source, "r+") as source:
        source.crs = "EPSG:32651"
    endpoint = "/api/change-results"
    payload = {**pair(env), "model_id": register(env)["model_id"], "request_id": str(uuid4())}
    response = env.client.post(endpoint, json=payload)
    assert response.status_code == 202, response.text
    task = response.json()["data"]
    task_path = f"/api/tasks/{task['task_id']}"
    old_path = f"{endpoint}/{payload['request_id']}"
    if shared_after:
        shared = env.client.post("/api/identification-results", json={
            "image_id": payload["after_image_id"], "model_id": payload["model_id"], "request_id": str(uuid4()),
        })
        assert shared.status_code == 202, shared.text
    runtime = Containers()
    runner = worker(env, runtime)
    if first_completed:
        assert asyncio.run(runner.run_once())
    runtime.started.clear()
    runtime.release.clear()
    with ThreadPoolExecutor() as executor:
        execute = executor.submit(lambda: asyncio.run(runner.run_once())) if not first_completed or second_running else None
        try:
            if execute is not None:
                assert runtime.started.wait(10)
            original = _detail(env, old_path)
            assert original["can_stop"] is True and original["can_cancel"] is False
            response = env.client.post(f"{task_path}/stop", json={"expected_attempt_no": 1})
            assert response.status_code == 200, response.text
            if execute is not None:
                assert response.json()["data"]["status"] == "STOPPING"
                if first_completed:
                    stopped_progress = _detail(env, old_path)
                    assert stopped_progress["status"] == "STOPPING"
                    assert stopped_progress["periods"]["before"] == original["periods"]["before"]
        finally:
            runtime.release.set()
        if execute is not None:
            assert execute.result(timeout=20)

    _wait_for_task(env, task_path, "STOPPED")
    stopped = _detail(env, old_path)
    assert stopped["status"] == "STOPPED" and stopped["matrix_status"] == "NOT_READY"
    assert stopped["inputs"] == original["inputs"]
    assert stopped["periods"]["after"]["task_status"] == "STOPPED"
    if shared_after:
        assert asyncio.run(runner.run_once())
        shared_result = _detail(env, f"/api/identification-results/{shared.json()['data']['result_id']}")
        assert shared_result["status"] == "SUCCEEDED"
        assert _detail(env, old_path)["periods"] == stopped["periods"]
    assert not asyncio.run(runner.run_once())

    fresh = env.client.post(endpoint, json={**payload, "request_id": str(uuid4())})
    assert fresh.status_code == 202, fresh.text
    new = fresh.json()["data"]
    assert new["task_id"] != task["task_id"]
    assert new["periods"]["after"]["source"] == ("REUSED" if shared_after else "CREATED")
    if first_completed:
        retained = stopped["periods"]["before"]
        assert retained["status"] == "SUCCEEDED"
        assert retained["area_status"] == "SUCCEEDED"
        assert retained["class_area_m2"] == original["periods"]["before"]["class_area_m2"]
        assert retained["classes"] == original["periods"]["before"]["classes"]
        assert retained["artifact_check"]["status"] == "AVAILABLE"
        assert retained["result_source"] == original["periods"]["before"]["result_source"]
        assert new["periods"]["before"]["source"] == "REUSED"
        assert new["periods"]["before"]["result_id"] == retained["result_id"]
    else:
        assert stopped["periods"]["before"]["task_status"] == "STOPPED"
        assert new["periods"]["before"]["source"] == "CREATED"
    assert _detail(env, old_path)["status"] == "STOPPED"
    assert [message["outcome"] for message in _detail(env, "/api/notifications")["items"]] == (
        ["success", "stopped"] if shared_after else ["stopped"]
    )


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_comparison_waits_for_cleanup_after_one_period_failed(inference_env, monkeypatch):
    from model_worker.runtime import RuntimeFailure
    from services.change import orchestration, submissions

    class BrokenCleanup(Containers):
        unavailable = True

        def cleanup(self, name):
            if self.unavailable:
                raise RuntimeFailure("CLEANUP_FAILED", "受控删除暂不可用")
            super().cleanup(name)

    env = inference_env
    monkeypatch.setattr(orchestration, "AsyncSessionLocal", env.sessions)
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *_: None)
    payload = {**pair(env), "model_id": register(env)["model_id"], "request_id": str(uuid4())}
    accepted = env.client.post("/api/change-results", json=payload)
    assert accepted.status_code == 202, accepted.text
    task_path = f"/api/tasks/{accepted.json()['data']['task_id']}"
    runtime = BrokenCleanup()
    runtime.failure = "TIMEOUT"
    runner = worker(env, runtime)
    with pytest.raises(RuntimeFailure) as fault:
        asyncio.run(runner.run_once())
    assert fault.value.code == "CLEANUP_FAILED"
    assert _detail(env, task_path)["can_stop"] is True

    response = env.client.post(f"{task_path}/stop", json={"expected_attempt_no": 1})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["status"] == "STOPPING"
    assert _detail(env, "/api/notifications")["items"] == []
    assert env.client.delete("/api/users/deleteUser").status_code == 409
    model_path = f"/api/models/{payload['model_id']}"
    model_blocked = env.client.delete(model_path)
    assert model_blocked.status_code == 409, model_blocked.text
    records = model_blocked.json()["data"]["versions"][0]["accounts"][0]["records"]
    assert {"record_type": "classification_comparison_task", "status": "STOPPING", "count": 1} in records

    runtime.unavailable = False
    resumed = worker(env, runtime)
    asyncio.run(resumed.recover())
    assert runtime.cleaned
    _wait_for_task(env, task_path, "STOPPED")
    assert [message["outcome"] for message in _detail(env, "/api/notifications")["items"]] == ["stopped"]
    assert not asyncio.run(resumed.run_once())
    assert env.client.delete(model_path).status_code == 200


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
@pytest.mark.parametrize("matrix_wins", [False, True])
def test_comparison_stop_and_matrix_commit_have_one_winner(inference_env, matrix_wins, monkeypatch):
    from services.change import mapping_execution, orchestration

    env = inference_env
    monkeypatch.setattr(orchestration, "AsyncSessionLocal", env.sessions)
    entered, release = Event(), Event()
    module, name = (mapping_execution, "_prepare") if matrix_wins else (orchestration, "_compute_frozen_matrix")
    operation = getattr(module, name)

    def hold_until_stopped(*args, **kwargs):
        entered.set()
        assert release.wait(15), "停止请求未释放阶段屏障"
        return operation(*args, **kwargs)

    monkeypatch.setattr(module, name, hold_until_stopped)
    # The shared fixture uses a Gauss–Krüger CRS with local UTM eastings.
    with rasterio.open(env.source, "r+") as source:
        source.crs = "EPSG:32651"
    payload = {**pair(env), "model_id": register(env)["model_id"], "request_id": str(uuid4())}
    response = env.client.post("/api/change-results", json=payload)
    assert response.status_code == 202, response.text
    task_path = f"/api/tasks/{response.json()['data']['task_id']}"
    request_path = f"/api/change-results/{payload['request_id']}"
    runner = worker(env, Containers())
    try:
        assert asyncio.run(runner.run_once())
        assert asyncio.run(runner.run_once())
        assert entered.wait(10), _detail(env, request_path)
        forming = _detail(env, request_path)
        assert forming["matrix_status"] == ("READY" if matrix_wins else "NOT_READY")
        assert forming["can_stop"] is not matrix_wins

        stopped = env.client.post(f"{task_path}/stop", json={"expected_attempt_no": 1})
        assert stopped.status_code == 200, stopped.text
        if matrix_wins:
            assert stopped.json()["data"]["target"]["mapping_status"] == "STOPPING"
        else:
            assert stopped.json()["data"]["status"] == "STOPPING"
            assert _detail(env, request_path)["status"] == "STOPPING"
        assert not _detail(env, "/api/notifications")["items"]
        assert env.client.post(f"{task_path}/removal-preview").status_code == 409
    finally:
        release.set()

    final = _wait_for_task(env, task_path, "PARTIAL" if matrix_wins else "STOPPED")
    comparison = _detail(env, request_path)
    assert [period["status"] for period in comparison["periods"].values()] == ["SUCCEEDED", "SUCCEEDED"]
    for period in comparison["periods"].values():
        assert env.client.get(f"/api/identification-results/history/{period['result_id']}").status_code == 200
    assert comparison["matrix_status"] == ("READY" if matrix_wins else "NOT_READY")
    assert comparison["mapping_status"] == ("STOPPED" if matrix_wins else "NOT_STARTED")
    assert not comparison.get("artifacts")
    assert [message["outcome"] for message in _detail(env, "/api/notifications")["items"]] == [
        "partial" if matrix_wins else "stopped",
    ]
    assert env.client.post(f"{task_path}/removal-preview").status_code == (409 if matrix_wins else 200)
    repeated = env.client.post(f"{task_path}/stop", json={"expected_attempt_no": 1})
    assert repeated.json()["data"]["status"] == final["status"]


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
@pytest.mark.parametrize("stop_retry", [True, False])
def test_stopping_one_running_binary_attempt_preserves_the_other_attempt_and_its_result(inference_env, stop_retry):
    env = inference_env
    payload = {**pair(env), "model_id": register_binary(env)["model_id"], "request_id": str(uuid4())}
    earlier = submit_binary(env, payload)
    runtime = BinaryContainers()
    runtime.failure = "TIMEOUT"
    runner = consumer(env, runtime)
    assert asyncio.run(runner.run_once())
    runtime.failure = None
    runtime.started.clear()
    runtime.release.clear()
    other_request_id = str(uuid4())
    other = submit_binary(env, {**payload, "request_id": other_request_id})
    retry_id = str(uuid4())
    retry = env.client.post(f"{TASKS}/{earlier['task_id']}/retry", json={
        "request_id": retry_id, "personal_task_id": earlier["personal_task_id"], "expected_attempt_no": 1,
    })
    assert retry.status_code == 202, retry.text
    assert retry.json()["data"]["task_id"] == other["task_id"]

    stopped_task, continuing_task = (earlier, other) if stop_retry else (other, earlier)
    stopped_request_id = retry_id if stop_retry else other_request_id
    stop_path = f"/api/tasks/{stopped_task['personal_task_id']}"
    other_path = f"/api/tasks/{continuing_task['personal_task_id']}"
    shared_path = f"{TASKS}/{other['task_id']}"
    unnumbered = {key: value for key, value in payload.items() if key != "request_id"}
    with ThreadPoolExecutor() as executor:
        execution = executor.submit(lambda: asyncio.run(runner.run_once()))
        try:
            assert runtime.started.wait(10)
            response = env.client.post(f"{stop_path}/stop", json={"expected_attempt_no": 2 if stop_retry else 1})
            assert response.status_code == 200, response.text
            data = response.json()["data"]
            assert (data["status"], data["stop_preserves_shared_work"]) == ("STOPPED", True)
            assert _detail(env, other_path)["status"] == "RUNNING"
            original = _detail(env, f"{TASKS}/requests/{stopped_request_id}")
            assert (original["status"], original["retry_original_allowed"]) == ("STOPPED", False)
            for progress in (_detail(env, shared_path), submit_binary(env, unnumbered)):
                assert (progress["personal_task_id"], progress["status"]) == (continuing_task["personal_task_id"], "RUNNING")
            assert [message["outcome"] for message in _detail(env, "/api/notifications")["items"]] == ["stopped", "failed"]
        finally:
            runtime.release.set()
        assert execution.result(timeout=20)

    assert _detail(env, other_path)["status"] == "SUCCEEDED"
    assert _detail(env, stop_path)["status"] == "STOPPED"
    assert _image_references(env) == {
        stopped_task["personal_task_id"]: "STOPPED", continuing_task["personal_task_id"]: "SUCCEEDED",
    }
    assert not _detail(env, f"{TASKS}/requests/{stopped_request_id}")["history_succeeded"]
    assert _detail(env, f"{shared_path}?personal_task_id={stopped_task['personal_task_id']}")["status"] == "STOPPED"
    for progress in (_detail(env, shared_path), submit_binary(env, unnumbered, code=200)):
        assert (progress["personal_task_id"], progress["status"]) == (continuing_task["personal_task_id"], "SUCCEEDED")
    messages = _detail(env, "/api/notifications")["items"]
    assert [message["outcome"] for message in messages] == (["success", "stopped", "failed"] if stop_retry else ["stopped", "failed"])
    stopped_message = next(message for message in messages if message["outcome"] == "stopped")
    stopped_message_path = f"/api/notifications/{stopped_message['id']}/open"
    history_preview = "/api/change-results/history/delete-preview"
    history_id = f"binary:{other['task_id']}"
    blocked = env.client.post(history_preview, json={"result_ids": [history_id]})
    assert blocked.json()["data"]["excluded"] == [{"result_id": history_id, "reason": "STOPPED_TASK", "references": []}]
    preview = env.client.post(f"{stop_path}/removal-preview")
    assert preview.status_code == 200, preview.text
    removed = env.client.post(f"{stop_path}/remove", json={"confirmation_token": preview.json()["data"]["confirmation_token"]})
    assert removed.status_code == 200, removed.text
    assert env.client.get(stop_path).status_code == 404
    target = env.client.post(stopped_message_path).json()["data"]["target"]
    assert target["status"] == "deleted" and "task_id" not in target
    assert _detail(env, other_path)["status"] == "SUCCEEDED"
    assert _image_references(env) == {continuing_task["personal_task_id"]: "SUCCEEDED"}
    after_removal = env.client.post(history_preview, json={"result_ids": [history_id]})
    assert after_removal.json()["data"]["deletable_ids"] == [history_id]
    switch_owner(env)
    assert env.client.post(f"{other_path}/stop", json={"expected_attempt_no": 1}).status_code == 404
    assert env.client.post(stopped_message_path).status_code == 404
