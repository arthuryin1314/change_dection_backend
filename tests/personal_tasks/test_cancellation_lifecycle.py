import asyncio
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Event
from uuid import uuid4

from psycopg2.errors import CheckViolation
import pytest
from sqlalchemy import text

from tests.support.accounts import ACCOUNT_CLOSURE_PATH, confirm_account_closure
from tests.support.inference import Containers, register, submit, wait_for_blocked_request, worker


pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("inference_env, upgrade", [("orm", False), ("migration", True)], indirect=["inference_env"])
def test_cancelled_business_records_can_be_stored_on_new_and_upgraded_databases(inference_env, upgrade):
    env = inference_env
    response = env.client.post("/api/identification-results", json={
        "image_id": env.image_id, "model_id": register(env)["model_id"],
    })
    assert response.status_code == 202, response.text
    result_id = response.json()["data"]["result_id"]
    with env.connection.cursor() as cursor:
        if upgrade:
            rollback = Path("migrations/rollback/043_queued_task_cancellation.sql").read_text(encoding="utf-8")
            migration = Path("migrations/043_queued_task_cancellation.sql").read_text(encoding="utf-8")
            cursor.execute(rollback)
            cursor.execute(migration)
            cursor.execute(migration)
            cursor.execute("SELECT status FROM inference_jobs WHERE result_id=%s", (result_id,))
            assert cursor.fetchone() == ("QUEUED",)
        cursor.execute("UPDATE personal_task_attempts SET status='CANCELLED', finished_at=now() WHERE business_id=%s",
                       (result_id,))
        cursor.execute("UPDATE classification_results SET status='CANCELLED', completed_at=now() WHERE id=%s",
                       (result_id,))
        cursor.execute("""
            UPDATE inference_jobs SET status='CANCELLED', version_id=NULL, finished_at=now() WHERE result_id=%s
            RETURNING status, started_at, finished_at IS NOT NULL, version_id
        """, (result_id,))
        assert cursor.fetchone() == ("CANCELLED", None, True, None)
        cursor.execute("""
            INSERT INTO change_results (user_id, request_id, status, phase, submitted_inputs, calculation_version,
                grid_policy_version, lease_owner, started_at, heartbeat_at, created_at)
            VALUES (%s, %s, 'CANCELLED', 'CANCELLED', '{}', '1', '1', 'fixture', now(), now(), now())
            RETURNING status
        """, (env.user.id, str(uuid4())))
        assert cursor.fetchone() == ("CANCELLED",)
        if upgrade:
            with pytest.raises(CheckViolation):
                cursor.execute(rollback)
            cursor.execute("ROLLBACK")
            cursor.execute("SELECT status FROM inference_jobs WHERE result_id=%s", (result_id,))
            assert cursor.fetchone() == ("CANCELLED",)


@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_cancellation_releases_worker_model_and_account_references(inference_env, monkeypatch):
    from services.image import storage

    env = inference_env
    monkeypatch.setattr(storage, "IMAGE_DIR", env.source.parent)
    model = register(env)
    submit(env, model)
    response = env.client.get("/api/tasks")
    assert response.status_code == 200, response.text
    (task,) = response.json()["data"]["items"]

    model_path = f"/api/models/{model['model_id']}"
    assert env.client.delete(model_path).status_code == 409
    blocked = env.client.delete(ACCOUNT_CLOSURE_PATH)
    assert blocked.status_code == 409
    assert blocked.json()["data"]["reason_code"] == "ACCOUNT_CLOSURE_BLOCKED"
    cancelled = env.client.post(f"/api/tasks/{task['id']}/cancel", json={"expected_attempt_no": 1})
    assert cancelled.status_code == 200, cancelled.text

    restarted = worker(env, Containers())
    asyncio.run(restarted.recover())
    assert not asyncio.run(restarted.run_once())
    deleted_model = env.client.delete(model_path)
    assert deleted_model.status_code == 200, deleted_model.text
    assert env.source.is_file()
    closed = confirm_account_closure(env.client)
    assert closed.status_code == 200, closed.text


@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_account_closure_waits_for_the_cancellation_transaction(inference_env, monkeypatch):
    from services.image import storage
    from services.personal_tasks import cancellation

    env = inference_env
    monkeypatch.setattr(storage, "IMAGE_DIR", env.source.parent)
    submit(env, register(env))
    (task,) = env.client.get("/api/tasks").json()["data"]["items"]
    entered, resume = Event(), Event()
    backend_pid = None
    finish_attempt = cancellation.finish_attempt

    async def pause_before_finish(db, *args):
        nonlocal backend_pid
        backend_pid = await db.scalar(text("SELECT pg_backend_pid()"))
        entered.set()
        assert await asyncio.to_thread(resume.wait, 10)
        return await finish_attempt(db, *args)

    monkeypatch.setattr(cancellation, "finish_attempt", pause_before_finish)
    with ThreadPoolExecutor(max_workers=2) as executor:
        cancelled = executor.submit(env.client.post, f"/api/tasks/{task['id']}/cancel", json={"expected_attempt_no": 1})
        try:
            assert entered.wait(5)
            closed = executor.submit(env.client.delete, ACCOUNT_CLOSURE_PATH)
            wait_for_blocked_request(env, backend_pid, closed)
        finally:
            resume.set()
        assert cancelled.result().status_code == 200
        response = closed.result()
        assert response.status_code == 409
        assert response.json()["data"]["reason_code"] == "ACCOUNT_CLOSURE_PREVIEW_REQUIRED"
        assert confirm_account_closure(env.client).status_code == 200
