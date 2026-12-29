import asyncio
from time import perf_counter
from uuid import uuid4

from fastapi.testclient import TestClient
from psycopg2.extras import Json
import pytest
from sqlalchemy import event

from tests.support.binary_change import BinaryContainers, TASKS, consumer, pair, register_binary, submit
from tests.support.inference import register, switch_owner


def test_personal_task_list_and_detail_require_an_account():
    from main import app

    client = TestClient(app)
    try:
        assert client.get("/api/tasks").status_code == 401
        assert client.get("/api/tasks/1").status_code == 401
        assert client.post("/api/tasks/1/removal-preview").status_code == 401
        assert client.post("/api/tasks/1/remove", json={"confirmation_token": "token"}).status_code == 401
    finally:
        client.close()


def _data(response):
    assert response.status_code == 200, response.text
    return response.json()["data"]


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_owner_can_query_real_queue_and_view_detail(inference_env, monkeypatch):
    from crud.inference.jobs import get_classification_job, mark_inference_started, start_job
    from crud.inference.worker_status import record_heartbeat
    from services.change import submissions

    env = inference_env
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *_: None)
    image_pair = pair(env)
    identification = register(env)
    binary = register_binary(env)
    first = env.client.post("/api/identification-results", json={
        "image_id": env.image_id, "model_id": identification["model_id"],
    })
    assert first.status_code == 202, first.text
    second = submit(env, {**image_pair, "model_id": binary["model_id"]})
    comparison = env.client.post("/api/change-results", json={
        **image_pair, "model_id": identification["model_id"], "request_id": str(uuid4()),
    })
    assert comparison.status_code == 202, comparison.text

    page = _data(env.client.get("/api/tasks?status=active&limit=20"))
    assert (page["total"], page["active_count"]) == (3, 3)
    tasks = {item["kind"]: item for item in page["items"]}
    first_task, second_task = tasks["identification"], tasks["binary_change"]
    assert first_task["target"]["model_id"] == identification["model_id"]
    assert (first_task["kind"], first_task["queue_position"], first_task["wait_reason"]) == (
        "identification", 1, "WORKER_OFFLINE",
    )
    assert (second_task["kind"], second_task["queue_position"], second_task["wait_reason"]) == (
        "binary_change", 2, "WORKER_OFFLINE",
    )
    comparison_task = tasks["classification_change"]
    assert comparison_task["target"]["model_id"] == identification["model_id"]
    assert comparison_task["title"] == "真实影像 → 后期"
    assert comparison_task["target"]["before_sha256"] == second_task["target"]["before_sha256"]
    assert comparison_task["target"]["after_sha256"] == second_task["target"]["after_sha256"]
    assert len(comparison_task["target"]["before_sha256"]) == 64
    assert comparison_task["target"]["model_version"] == "1.0.0"
    assert comparison_task["periods"]["before"]["source"] == "WAITING"
    assert comparison_task["periods"]["after"]["source"] == "CREATED"
    assert comparison_task["periods"]["before"]["queue_position"] == 1
    assert comparison_task["periods"]["after"]["queue_position"] == 3
    path = f"/api/tasks/{second_task['id']}"
    detail = _data(env.client.get(path))
    assert detail["target"]["id"] == second["task_id"]
    assert detail["queue_position"] == 2
    assert detail["revision"] >= second_task["revision"]
    assert [(attempt["number"], attempt["status"]) for attempt in detail["attempts"]] == [(1, "PROCESSING")]
    assert _data(env.client.get(f"{TASKS}/{second['task_id']}"))["status"] == "QUEUED"
    assert _data(env.client.get("/api/tasks?page=10&limit=20")) == {"total": 3, "active_count": 3, "items": []}

    async def start_first_period():
        async with env.sessions.begin() as db:
            job = await get_classification_job(db, first.json()["data"]["result_id"], lock=True)
            start_job(job, container_name="task-73", worker_id="test-worker", gpu_devices=["0"])
            await db.flush()
            assert await mark_inference_started(db, job.id, worker_id="test-worker", container_name="task-73")
            await record_heartbeat(db, "test-worker")

    asyncio.run(start_first_period())
    progress = _data(env.client.get(f"/api/tasks/{comparison_task['id']}"))
    assert progress["status"] == "RUNNING" and progress["wait_reason"] is None
    assert progress["periods"]["before"]["execution_stage"] == "INFERENCING"
    assert progress["periods"]["after"]["wait_reason"] == "QUEUED"
    assert progress["periods"]["after"]["queue_position"] == 2
    assert progress["updated_at"] > comparison_task["updated_at"]

    async def checkpoint(running: bool):
        async with env.sessions.begin() as db:
            job = await get_classification_job(db, first.json()["data"]["result_id"], lock=True)
            if running:
                job.execution_stage = "RECOVERING"
            else:
                job.record_failure({"code": "TIMEOUT"}, cleaned=False)

    first_path = f"/api/tasks/{first_task['id']}"
    asyncio.run(checkpoint(True))
    recovering = _data(env.client.get(first_path))
    assert (recovering["phase"], recovering["wait_reason"]) == ("INFERENCING", "VERIFYING")
    asyncio.run(checkpoint(False))
    failed = _data(env.client.get(first_path))
    assert (failed["status"], failed["phase"]) == ("FAILED", "INFERENCING")

    # A removed personal model may have the same number as a current system model.
    legacy_model = Json({"id": binary["model_id"], "name": "旧个人模型"})
    with env.connection.cursor() as cursor:
        cursor.execute("""
            UPDATE classification_results SET source_snapshot = jsonb_set(source_snapshot::jsonb, '{model}', %s::jsonb)
            WHERE id = %s
        """, (legacy_model, first.json()["data"]["result_id"]))
        cursor.execute("""
            UPDATE change_results SET submitted_inputs = jsonb_set(submitted_inputs::jsonb, '{model}', %s::jsonb)
            WHERE id = %s
        """, (legacy_model, comparison_task["target"]["result_id"]))
    legacy_tasks = {item["kind"]: item for item in _data(env.client.get("/api/tasks"))["items"]}
    for kind in ("identification", "classification_change"):
        target = legacy_tasks[kind]["target"]
        assert target["model_id"] is None
        assert target["model_name"] == "旧个人模型"
    assert legacy_tasks["identification"]["retry_unavailable_reason"] == "找不到任务使用的模型版本，请核对后选择可用模型。"

    switch_owner(env)
    env.user.is_admin = True
    assert _data(env.client.get("/api/tasks")) == {"items": [], "total": 0, "active_count": 0}
    assert env.client.get(path).status_code == 404


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_failed_history_is_page_bounded_and_detail_keeps_earlier_reason(inference_env):
    env = inference_env
    with env.connection.cursor() as cursor:
        cursor.execute("""
            WITH comparisons AS (
                INSERT INTO change_results (
                    request_id, user_id, phase, submitted_inputs, calculation_version, grid_policy_version,
                    status, lease_owner, started_at, heartbeat_at, completed_at, error_http_status,
                    error_code, error_message, created_at
                )
                SELECT gen_random_uuid()::TEXT, %s, 'FAILED', '{}', '1', '1', 'FAILED', 'legacy-owner',
                       now(), now(), now(), 409, 'INPUT_VERSION_UNAVAILABLE', '原始影像已不可用', now()
                FROM generate_series(1, 101) RETURNING id, user_id
            ), tasks AS (
                INSERT INTO personal_tasks (id, user_id, kind, current_attempt_no, created_at)
                SELECT id, user_id, 'classification_change', 2, now() FROM comparisons RETURNING id
            )
            INSERT INTO personal_task_attempts (task_id, attempt_no, business_id, status, started_at, finished_at, failure)
            SELECT id, attempt, id::TEXT, CASE WHEN attempt=2 THEN 'PROCESSING' ELSE 'FAILED' END, now(),
                   CASE WHEN attempt=1 THEN now() END,
                   CASE WHEN attempt = 1 THEN '{"code":"GRID_MISMATCH"}'::JSON END
            FROM tasks CROSS JOIN generate_series(1, 2) AS attempt
        """, (env.user.id,))

    engine = env.sessions.kw["bind"].sync_engine
    statements = []

    @event.listens_for(engine, "before_cursor_execute")
    def collect(_connection, _cursor, statement, *_):
        statements.append(statement)

    for limit in (20, 100):
        elapsed = []
        for _ in range(10):
            statements.clear()
            started = perf_counter()
            page = _data(env.client.get(f"/api/tasks?kind=classification_change&status=failed&limit={limit}"))
            elapsed.append((perf_counter() - started) * 1000)
            assert (len(page["items"]), page["total"], page["active_count"]) == (limit, 101, 0)
            assert len(statements) == 1
        print(f"个人任务 {limit} 条，查询 {len(statements)} 次，10 个样本，最大耗时 {max(elapsed):.1f} ms")
    detail = _data(env.client.get(f"/api/tasks/{page['items'][0]['id']}"))
    assert detail["failure_reason"] == "原始影像已不可用"
    assert detail["retry_unavailable_reason"] == "原影像文件已不可用，无法重试"
    assert detail["attempts"][0]["status"] == "FAILED"
    assert [(attempt["number"], attempt["failure_reason"]) for attempt in detail["attempts"]] == [
        (2, "原始影像已不可用"), (1, "两期影像的空间网格不匹配，无法完成分类对比"),
    ]


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_message_target_rechecks_owner_on_open(inference_env):
    from services.notifications.operations import finish_operation, register_operation

    env = inference_env
    submit(env, {**pair(env), "model_id": register_binary(env)["model_id"]})
    (task,) = _data(env.client.get("/api/tasks"))["items"]

    async def add_message(user_id):
        async with env.sessions.begin() as db:
            operation_id = await register_operation(db, operation_type="binary_change", initiator_id=user_id)
            await finish_operation(
                db, operation_type="binary_change", operation_id=operation_id,
                outcome="failed", title="二值检测失败", reason="检测超时", target_id=task["id"],
            )

    def open_message():
        page = _data(env.client.get("/api/notifications"))
        notification = next(item for item in page["items"] if item["operation_type"] == "binary_change")
        return _data(env.client.post(f"/api/notifications/{notification['id']}/open"))["target"]

    asyncio.run(add_message(env.user.id))
    assert open_message() == {"status": "available", "task_id": task["id"]}
    switch_owner(env)
    env.user.is_admin = True
    asyncio.run(add_message(env.user.id))
    assert open_message()["status"] == "deleted"


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_deleting_successful_history_removes_task_and_keeps_message(inference_env):
    env = inference_env
    submission = submit(env, {**pair(env), "model_id": register_binary(env)["model_id"]})
    assert asyncio.run(consumer(env, BinaryContainers()).run_once())
    (task,) = _data(env.client.get("/api/tasks"))["items"]
    page = _data(env.client.get("/api/notifications"))
    message = next(item for item in page["items"] if item["operation_type"] == "binary_change")
    history = "/api/change-results/history"
    preview = _data(env.client.post(f"{history}/delete-preview", json={
        "result_ids": [f"binary:{submission['task_id']}"],
    }))
    _data(env.client.post(f"{history}/delete-confirm", json={"confirmation_token": preview["confirmation_token"]}))
    assert _data(env.client.get("/api/tasks"))["items"] == []
    assert env.client.get(f"/api/tasks/{task['id']}").status_code == 404
    opened = _data(env.client.post(f"/api/notifications/{message['id']}/open"))
    assert opened["item"]["outcome"] == "success"
    assert opened["target"]["status"] == "deleted"


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_failed_detail_reports_missing_assets_and_an_offline_version(inference_env):
    env = inference_env
    model = register_binary(env)
    submit(env, {**pair(env), "model_id": model["model_id"]})
    runtime = BinaryContainers()
    runtime.failure = "TIMEOUT"
    assert asyncio.run(consumer(env, runtime).run_once())
    (task,) = _data(env.client.get("/api/tasks?status=failed"))["items"]
    target = f"/api/tasks/{task['id']}"
    assert _data(env.client.get(target))["retry_unavailable_reason"] is None

    with env.connection.cursor() as cursor:
        cursor.execute("SELECT storage_key, asset_index FROM system_model_versions WHERE id=%s", (model["version_id"],))
        storage_key, assets = cursor.fetchone()
        env.store.asset_path(storage_key, assets[0]["sha256"]).unlink()
    assert "暂时不可用" in _data(env.client.get(target))["retry_unavailable_reason"]

    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='OFFLINE' WHERE id=%s", (model["version_id"],))
    assert "已停用" in _data(env.client.get(target))["retry_unavailable_reason"]
