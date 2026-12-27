"""Independent business acceptance and final notification accounting."""
import asyncio
from pathlib import Path
from uuid import uuid4

import rasterio

from model_worker.runtime import RuntimeFailure
from tests.support.binary_change import BinaryContainers, consumer, pair, register_binary, submit
from tests.support.inference import Containers, register, submit as submit_identification, worker
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


def test_binary_retry_has_two_outcomes_but_replays_add_none(inference_env):
    env = inference_env
    request = {**pair(env), "model_id": register_binary(env)["model_id"]}
    original_id = submit(env, request)["task_id"]
    assert submit(env, request)["task_id"] == original_id

    with env.connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM notification_operations WHERE operation_type='binary_change'")
        assert cursor.fetchone() == (1,)

    class Timeout(BinaryContainers):
        def prepare_inference(self, manifest, dependency_sha256, image_digest):
            raise RuntimeFailure("TIMEOUT", "内部详情")

    assert asyncio.run(consumer(env, Timeout()).run_once())
    assert submit(env, request)["task_id"] == original_id
    recovered_worker = consumer(env, BinaryContainers())
    assert asyncio.run(recovered_worker.run_once())
    assert submit(env, request, 200)["task_id"] == original_id
    asyncio.run(recovered_worker.recover())
    asyncio.run(recovered_worker.recover())
    with env.connection.cursor() as cursor:
        cursor.execute("""
            SELECT outcome, target_id, reason FROM operation_notifications
            WHERE recipient_id=%s AND operation_type='binary_change' ORDER BY id
        """, (env.user.id,))
        failed, succeeded = cursor.fetchall()
        assert failed[0] == "failed" and succeeded[0] == "success"
        assert failed[1] == succeeded[1]
        assert failed[2] and "内部详情" not in failed[2]


def test_comparison_registers_only_independent_attempts_and_clusters_retry(inference_env, monkeypatch):
    from services.change import orchestration, submissions

    env = inference_env
    scheduled = []
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: scheduled.append(args))
    monkeypatch.setattr(orchestration, "AsyncSessionLocal", env.sessions)
    request_id = str(uuid4())
    with rasterio.open(env.source, "r+") as source:
        source.crs = "EPSG:3857"
    payload = {**pair(env), "model_id": register(env)["model_id"]}
    path = "/api/change-results"
    first = env.client.post(path, json={**payload, "request_id": request_id})
    assert first.status_code == 202, first.text
    duplicate = env.client.post(path, json={**payload, "request_id": str(uuid4())})
    assert duplicate.status_code == 202, duplicate.text
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT kind FROM personal_tasks ORDER BY id")
        assert cursor.fetchall() == [("classification_change",)]
    assert len(scheduled) == 1

    runtime = Containers()
    runtime.failure = "TIMEOUT"
    inference = worker(env, runtime)
    assert asyncio.run(inference.run_once())
    runtime.failure = None
    assert asyncio.run(inference.run_once())
    asyncio.run(orchestration.run_change_orchestration(*scheduled.pop()))

    retry = env.client.post(f"{path}/{request_id}/retry", json={"request_id": str(uuid4())})
    assert retry.status_code == 202, retry.text
    assert asyncio.run(inference.run_once())
    asyncio.run(orchestration.run_change_orchestration(*scheduled.pop()))
    reused = env.client.post(path, json={**payload, "request_id": str(uuid4())})
    assert reused.status_code == 202, reused.text
    asyncio.run(orchestration.run_change_orchestration(*scheduled.pop()))

    with env.connection.cursor() as cursor:
        cursor.execute("""
            SELECT kind, current_attempt_no, attempt_no, status, failure->>'code'
            FROM personal_tasks JOIN personal_task_attempts ON task_id=id ORDER BY attempt_no
        """)
        assert cursor.fetchall() == [
            ("classification_change", 2, 1, "FAILED", "IDENTIFICATION_EXECUTION_FAILED"),
            ("classification_change", 2, 2, "SUCCEEDED", None),
        ]
        cursor.execute("""
            SELECT operation_type, outcome, target_id FROM operation_notifications
            WHERE recipient_id=%s AND operation_type IN ('identification', 'classification_change') ORDER BY id
        """, (env.user.id,))
        failed, succeeded = cursor.fetchall()
        assert failed[:2] == ("classification_change", "failed")
        assert succeeded[:2] == ("classification_change", "success")
        assert failed[2] == succeeded[2]

        upgrade = Path("migrations/027_personal_tasks.sql").read_text(encoding="utf-8")
        cursor.execute(Path("migrations/rollback/027_personal_tasks.sql").read_text(encoding="utf-8"))
        cursor.execute(upgrade)
        cursor.execute("""
            SELECT kind, current_attempt_no, attempt_no, status, operation_id
            FROM personal_tasks JOIN personal_task_attempts ON task_id=id ORDER BY attempt_no
        """)
        assert cursor.fetchall() == [
            ("classification_change", 2, 1, "FAILED", None),
            ("classification_change", 2, 2, "SUCCEEDED", None),
        ]
        cursor.execute("""
            SELECT count(*), count(target_id) FROM operation_notifications WHERE operation_type='classification_change'
        """)
        assert cursor.fetchone() == (2, 0)
        # Loss of source-disposition evidence later must not relabel internal calculations.
        cursor.execute("UPDATE change_requests SET before_source=NULL, after_source=NULL")
        cursor.execute(upgrade)
        cursor.execute("SELECT kind, current_attempt_no FROM personal_tasks")
        assert cursor.fetchall() == [("classification_change", 2)]


def test_identification_retry_keeps_failed_attempt_and_reuse_sends_no_message(inference_env):
    env = inference_env
    model = register(env)
    first = submit_identification(env, model)
    assert submit_identification(env, model) == first

    runtime = Containers()
    inference = worker(env, runtime)
    runtime.failure = "TIMEOUT"
    assert asyncio.run(inference.run_once())
    retry = submit_identification(env, model)
    assert retry != first
    runtime.failure = None
    assert asyncio.run(inference.run_once())

    reused = env.client.post("/api/identification-results", json={"image_id": env.image_id, "model_id": model["model_id"]})
    assert reused.status_code == 200, reused.text
    assert reused.json()["data"]["result_id"] == retry
    with env.connection.cursor() as cursor:
        cursor.execute("""
            SELECT task_id, attempt_no, business_id, status FROM personal_task_attempts ORDER BY attempt_no
        """)
        timed_out, succeeded = cursor.fetchall()
        assert timed_out[1:] == (1, first, "TIMEOUT")
        assert succeeded[1:] == (2, retry, "SUCCEEDED")
        assert timed_out[0] == succeeded[0]
        cursor.execute("""
            SELECT outcome, target_id FROM operation_notifications WHERE operation_type='identification' ORDER BY id
        """)
        assert cursor.fetchall() == [("failed", timed_out[0]), ("success", timed_out[0])]
