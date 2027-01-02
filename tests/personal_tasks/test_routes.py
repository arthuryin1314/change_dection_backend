import asyncio
from datetime import datetime, timedelta, timezone
from hashlib import sha256
from time import perf_counter
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

from fastapi import FastAPI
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


def test_task_list_accepts_vector_export_filter(monkeypatch):
    from router.personal_tasks import routes
    from schemas.personal_tasks.contracts import TaskList

    app = FastAPI()
    app.include_router(routes.router)
    app.dependency_overrides[routes.get_current_user] = lambda: SimpleNamespace(id=7)
    db = object()
    app.dependency_overrides[routes.get_db] = lambda: db
    get_page = AsyncMock(return_value=TaskList(items=[], total=0, active_count=0))
    monkeypatch.setattr(routes.queries, "get_page", get_page)

    with TestClient(app) as client:
        assert _data(client.get("/api/tasks?kind=vector_export&status=active")) == {
            "items": [], "total": 0, "active_count": 0,
        }
    get_page.assert_awaited_once_with(db, 7, page=1, limit=20, kind="vector_export", status="active")


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_vector_task_and_message_follow_result_deletion(inference_env, monkeypatch):
    from crud.accounts.users import get_user_by_id
    from models.classification_results import ClassificationResult
    from models.exports import VectorExport
    from services.exports.artifacts import product
    from services.identification.vector_export import get_vector_source
    from services.personal_tasks.exports import accept_export_task, record_export_outcome

    env = inference_env
    result_id = uuid4().hex
    monkeypatch.setenv("VECTOR_EXPORT_DIR", str(env.root / "vector-exports"))

    async def seed_exports():
        now = datetime.now(timezone.utc)
        async with env.sessions.begin() as db:
            await get_user_by_id(db, env.user.id, lock=True)
            db.add(ClassificationResult(
                id=result_id, user_id=env.user.id, identity_sha256="a" * 64,
                image_content_sha256="b" * 64, weight_content_sha256="c" * 64,
                inference_parameters={}, classification_scheme_version="1", pipeline_version="1",
                grid_policy_version="1", status="SUCCEEDED", lease_owner="test",
                started_at=now, heartbeat_at=now, completed_at=now,
            ))
            source = await get_vector_source(db, env.user.id, result_id)
            assert source is not None
            old_id = await accept_export_task(db, user_id=env.user.id, now=now)
            queued_id = await accept_export_task(db, user_id=env.user.id, now=now)
            ready_id = await accept_export_task(db, user_id=env.user.id, now=now)
            old = VectorExport(
                task_id=old_id, user_id=env.user.id, source="identification", result_id=result_id, format="gpkg",
                status="failed", reason="矢量文件生成失败，请重新生成。", created_at=now, updated_at=now,
                source_key=source.fingerprint,
            )
            queued = VectorExport(
                task_id=queued_id, user_id=env.user.id, source="identification", result_id=result_id, format="shp",
                status="queued", created_at=now, updated_at=now, source_key=source.fingerprint,
            )
            ready = VectorExport(
                task_id=ready_id, user_id=env.user.id, source="identification", result_id=result_id, format="gpkg",
                status="ready", source_name="真实影像", created_at=now, updated_at=now,
                expires_at=now + timedelta(hours=24), size_bytes=4096, source_key=source.fingerprint,
            )
            db.add_all([old, queued, ready])
            await db.flush()
            ready_file = product(ready.id, ready.format)
            ready_file.parent.mkdir(parents=True)
            contents = bytes(4096)
            ready_file.write_bytes(contents)
            ready.content_sha256 = sha256(contents).hexdigest()
            ready.content_mtime_ns = ready_file.stat().st_mtime_ns
            await record_export_outcome(db, old, now)
            await record_export_outcome(db, ready, now)
            await record_export_outcome(db, ready, now)
            return old_id, queued_id, ready_id, ready_file

    old_id, queued_id, ready_id, ready_file = asyncio.run(seed_exports())
    queued_path, ready_path = f"/api/tasks/{queued_id}", f"/api/tasks/{ready_id}"
    page = _data(env.client.get("/api/tasks?kind=vector_export&status=active"))
    (queued,) = page["items"]
    assert page["total"] == page["active_count"] == 1
    assert (queued["id"], queued["status"], queued["export_item"]["status"]) == (queued_id, "QUEUED", "queued")
    assert queued["title"] == f"地物识别 · 矢量导出 · 成果 #{result_id[:8]}… · Shapefile"
    ready = _data(env.client.get(ready_path))
    assert ready["target"] is None
    assert (ready["status"], ready["export_item"]["status"], ready["export_item"]["size_bytes"]) == (
        "SUCCEEDED", "ready", 4096,
    )
    assert [attempt["status"] for attempt in ready["attempts"]] == ["SUCCEEDED"]
    assert ready["title"] == "地物识别 · 矢量导出 · 真实影像 · GeoPackage"
    blocked = env.client.delete("/api/users/deleteUser")
    assert blocked.status_code == 409 and "矢量导出" in blocked.json()["message"]

    success, old_message = _data(env.client.get("/api/notifications"))["items"]
    assert (success["operation_type"], success["outcome"]) == ("vector_export", "success")
    opened = _data(env.client.post(f"/api/notifications/{success['id']}/open"))
    assert opened["target"] == {"status": "available", "task_id": ready_id}
    ready_file.unlink()
    missing = _data(env.client.get(ready_path))["export_item"]
    assert (missing["status"], missing["reason"]) == ("unavailable", "已生成的矢量文件不可用，请重新生成。")

    history = "/api/identification-results/history/delete"
    preview = _data(env.client.post(f"{history}-preview", json={"result_ids": [result_id]}))
    confirmation = {"confirmation_token": preview["confirmation_token"]}
    deleted = _data(env.client.post(f"{history}-confirm", json=confirmation))
    assert deleted["deleted_ids"] == [result_id]
    completed = _data(env.client.get(ready_path))
    assert (completed["status"], completed["export_item"]["status"]) == ("SUCCEEDED", "unavailable")
    historical = _data(env.client.get(f"/api/tasks/{old_id}"))
    assert (historical["status"], historical["export_item"]["status"]) == ("FAILED", "unavailable")
    assert "已删除" in historical["export_item"]["reason"]
    cancelled = _data(env.client.get(queued_path))
    assert (cancelled["status"], cancelled["export_item"]["status"]) == ("CANCELLED", "unavailable")
    (attempt,) = cancelled["attempts"]
    assert attempt["status"] == "CANCELLED" and attempt["finished_at"] is not None
    assert "已删除" in cancelled["failure_reason"]
    assert attempt["failure_reason"] == cancelled["failure_reason"]
    assert env.client.post(f"{queued_path}/removal-preview").status_code == 409
    notice, existing, earlier = _data(env.client.get("/api/notifications"))["items"]
    assert (existing["id"], existing["outcome"]) == (success["id"], "success")
    assert (earlier["id"], earlier["outcome"]) == (old_message["id"], "failed")
    assert (notice["operation_type"], notice["outcome"], notice["title"]) == (
        "vector_export", "cancelled", queued["title"],
    )
    assert notice["reason"] == cancelled["failure_reason"]

    replayed = env.client.post(f"{history}-confirm", json=confirmation)
    assert replayed.status_code == 409
    replayed_data = replayed.json()["data"]
    assert replayed_data["error_code"] == "HISTORY_DELETE_PREVIEW_CHANGED"
    assert replayed_data["preview"]["deletable_ids"] == []
    assert [item["id"] for item in _data(env.client.get("/api/notifications"))["items"]] == [
        notice["id"], success["id"], old_message["id"],
    ]
    for message in (notice, existing, earlier):
        opened = _data(env.client.post(f"/api/notifications/{message['id']}/open"))
        assert opened["target"]["status"] == "deleted"
        assert "task_id" not in opened["target"]

    switch_owner(env)
    assert env.client.get(ready_path).status_code == env.client.get(queued_path).status_code == 404
    assert env.client.post(f"/api/notifications/{success['id']}/open").status_code == 404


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
    binary_request_id = str(uuid4())
    second = submit(env, {
        **image_pair, "model_id": binary["model_id"], "request_id": binary_request_id,
        "selected_version_id": binary["version_id"], "selected_version": "1.0.0",
    })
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
    engine = env.sessions.kw["bind"].sync_engine
    statements = []

    def collect(_connection, _cursor, statement, *_):
        statements.append(statement)

    event.listen(engine, "before_cursor_execute", collect)
    try:
        detail = _data(env.client.get(path))
    finally:
        event.remove(engine, "before_cursor_execute", collect)
    assert detail["target"]["id"] == second["task_id"]
    assert detail["target"]["request_id"] == binary_request_id
    assert detail["target"]["selected_model_version_id"] == binary["version_id"]
    assert detail["target"]["selected_model_version"] == "1.0.0"
    assert detail["queue_position"] == 2
    assert detail["revision"] >= second_task["revision"]
    assert [(attempt["number"], attempt["status"]) for attempt in detail["attempts"]] == [(1, "PROCESSING")]
    assert len(statements) == 1, "排队任务详情应在一次数据库读取内返回任务状态和原提交回执"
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
def test_interleaved_task_details_remain_current_and_private(inference_env):
    from crud.inference.worker_status import record_heartbeat
    from utils.security.get_user_by_token import get_current_user
    from utils.security.jwt_utils import create_access_token

    env = inference_env
    model = register(env)
    first_user = env.user.id
    switch_owner(env)
    second_user = env.user.id
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE user_info SET is_admin = false WHERE id = %s", (first_user,))
        cursor.execute(
            "INSERT INTO images (user_id, image_name, img_path) "
            "SELECT %s, image_name, img_path FROM images WHERE id = %s RETURNING id",
            (second_user, env.image_id),
        )
        second_image = cursor.fetchone()[0]
    env.client.app.dependency_overrides.pop(get_current_user)
    first_headers = {"Authorization": f"Bearer {create_access_token(first_user)}"}
    second_headers = {"Authorization": f"Bearer {create_access_token(second_user)}"}

    def submit_identification(headers, image_id):
        request_id = str(uuid4())
        response = env.client.post("/api/identification-results", headers=headers, json={
            "image_id": image_id, "model_id": model["model_id"], "request_id": request_id,
        })
        assert response.status_code == 202, response.text
        return f"/api/tasks/{response.json()['data']['task_id']}", request_id

    first_path, first_request = submit_identification(first_headers, env.image_id)
    second_path, second_request = submit_identification(second_headers, second_image)
    first = _data(env.client.get(first_path, headers=first_headers))
    assert (first["target"]["request_id"], first["queue_position"], first["wait_reason"]) == (first_request, 1, "WORKER_OFFLINE")
    assert env.client.get(first_path, headers=second_headers).status_code == 404
    second = _data(env.client.get(second_path, headers=second_headers))
    assert (second["target"]["request_id"], second["queue_position"], second["wait_reason"]) == (second_request, 2, "WORKER_OFFLINE")
    assert env.client.get(second_path, headers=first_headers).status_code == 404

    async def announce_worker():
        async with env.sessions.begin() as db:
            await record_heartbeat(db, "detail-worker")

    asyncio.run(announce_worker())
    response = env.client.post(f"{first_path}/cancel", headers=first_headers, json={"expected_attempt_no": 1})
    assert response.status_code == 200, response.text
    second = _data(env.client.get(second_path, headers=second_headers))
    assert (second["target"]["request_id"], second["queue_position"], second["wait_reason"]) == (second_request, 1, "QUEUED")
    first = _data(env.client.get(first_path, headers=first_headers))
    assert first["target"]["request_id"] == first_request and first["status"] == "CANCELLED"
    assert env.client.get(first_path, headers=second_headers).status_code == 404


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
