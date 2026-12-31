"""Independent business acceptance and final notification accounting."""
import asyncio
from pathlib import Path
from uuid import uuid4

from psycopg2.extras import Json
import pytest
import rasterio

from model_worker.runtime import RuntimeFailure
from tests.support.binary_change import BinaryContainers, TASKS, consumer, pair, register_binary, submit
from tests.support.inference import Containers, register, submit as submit_identification, worker
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


def test_binary_retry_has_two_outcomes_but_replays_add_none(inference_env):
    env = inference_env
    request = {**pair(env), "model_id": register_binary(env)["model_id"], "request_id": str(uuid4())}
    original = submit(env, request)
    original_id = original["task_id"]
    assert submit(env, request)["task_id"] == original_id

    with env.connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM notification_operations WHERE operation_type='binary_change'")
        assert cursor.fetchone() == (1,)

    class Timeout(BinaryContainers):
        def prepare_inference(self, manifest, dependency_sha256, image_digest):
            raise RuntimeFailure("TIMEOUT", "内部详情")

    assert asyncio.run(consumer(env, Timeout()).run_once())
    failed_replay = submit(env, request, 200)
    assert (failed_replay["task_id"], failed_replay["status"]) == (original_id, "TIMEOUT")
    retry_path = f"{TASKS}/{original_id}/retry"
    retry_request = {
        "request_id": str(uuid4()), "personal_task_id": original["personal_task_id"],
        "expected_attempt_no": original["attempt_no"],
    }
    for _ in range(2):
        retry = env.client.post(retry_path, json=retry_request)
        assert retry.status_code == 202, retry.text
        retry_receipt = retry.json()["data"]
        assert (retry_receipt["task_id"], retry_receipt["request_attempt_no"]) == (original_id, 2)

    recovered_worker = consumer(env, BinaryContainers())
    assert asyncio.run(recovered_worker.run_once())
    original_replay = submit(env, request, 200)
    assert (original_replay["task_id"], original_replay["request_attempt_no"]) == (original_id, 1)
    retry_replay = env.client.post(retry_path, json=retry_request)
    assert retry_replay.status_code == 200, retry_replay.text
    retry_receipt = retry_replay.json()["data"]
    assert (retry_receipt["task_id"], retry_receipt["request_attempt_no"]) == (original_id, 2)
    asyncio.run(recovered_worker.recover())
    asyncio.run(recovered_worker.recover())
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM notification_operations WHERE operation_type='binary_change'")
        assert cursor.fetchone() == (2,)
        cursor.execute("""
            SELECT outcome, target_id, reason FROM operation_notifications
            WHERE recipient_id=%s AND operation_type='binary_change' ORDER BY id
        """, (env.user.id,))
        failed, succeeded = cursor.fetchall()
        assert failed[0] == "failed" and succeeded[0] == "success"
        assert failed[1] == succeeded[1]
        assert failed[2] and "内部详情" not in failed[2]


@pytest.mark.parametrize("legacy_period_shape", [False, True], ids=["structured-periods", "legacy-periods"])
def test_comparison_registers_only_independent_attempts_and_clusters_retry(inference_env, monkeypatch, legacy_period_shape):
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
        cursor.execute("""
            UPDATE inference_jobs SET created_at=created_at - interval '1 second'
            WHERE result_id=(SELECT submitted_inputs->'before'->>'result_id' FROM change_results WHERE request_id=%s)
        """, (request_id,))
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
    receipt = reused.json()["data"]
    assert receipt["status"] == "SUCCEEDED" and receipt["disposition"] == "REUSED"
    assert receipt["result_id"] == retry.json()["data"]["result_id"]
    assert not scheduled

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

        if legacy_period_shape:
            cursor.execute("UPDATE change_results SET error_data=%s WHERE request_id=%s", (
                Json({"periods": {"before": {"status": "FAILED", "reason": "TIMEOUT: 私有诊断"}}}), request_id,
            ))
        upgrade = Path("migrations/027_personal_tasks.sql").read_text(encoding="utf-8")
        cursor.execute(Path("migrations/rollback/047_binary_result_repairs.sql").read_text(encoding="utf-8"))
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
        # Restore the current attempt schema before the Web reads the backfilled tasks.
        cursor.execute(Path("migrations/046_running_task_stops.sql").read_text(encoding="utf-8"))
        cursor.execute(Path("migrations/047_binary_result_repairs.sql").read_text(encoding="utf-8"))

    listed = env.client.get("/api/tasks")
    assert listed.status_code == 200, listed.text
    tasks = listed.json()["data"]["items"]
    loaded = env.client.get(f"/api/tasks/{tasks[0]['id']}")
    assert loaded.status_code == 200, loaded.text
    detail = loaded.json()["data"]
    by_number = {attempt["number"]: attempt for attempt in detail["attempts"]}
    assert by_number[1]["status"] == "FAILED"
    reason = by_number[1]["failure_reason"]
    assert "前期：地物识别超时，请稍后重新识别" in reason
    assert "私有诊断" not in reason
    assert by_number[2]["status"] == "SUCCEEDED"


def test_identification_retry_keeps_failed_attempt_and_reuse_sends_no_message(inference_env):
    env = inference_env
    model = register(env)
    path = "/api/identification-results"
    payload = {"request_id": str(uuid4()), "image_id": env.image_id, "model_id": model["model_id"]}
    response = env.client.post(path, json=payload)
    assert response.status_code == 202, response.text
    submission = response.json()["data"]
    first = submission["result_id"]
    assert env.client.post(path, json=payload).json()["data"]["result_id"] == first

    runtime = Containers()
    inference = worker(env, runtime)
    runtime.failure = "TIMEOUT"
    assert asyncio.run(inference.run_once())
    retried = env.client.post(f"{path}/{first}/retry", json={
        "request_id": str(uuid4()), "task_id": submission["task_id"], "attempt_no": submission["attempt_no"],
    })
    assert retried.status_code == 202, retried.text
    retry = retried.json()["data"]["result_id"]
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


@pytest.mark.parametrize("comparison_first", [False, True], ids=["standalone-first", "comparison-first"])
def test_explicit_identification_submissions_keep_distinct_tasks_when_sharing_one_job(inference_env, monkeypatch, comparison_first):
    from services.change import submissions

    env = inference_env
    model = register(env)
    if comparison_first:
        monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: None)
        comparison = env.client.post("/api/change-results", json={
            **pair(env), "model_id": model["model_id"], "request_id": str(uuid4()),
        })
        assert comparison.status_code == 202, comparison.text

    first = submit_identification(env, model)
    assert submit_identification(env, model) == first
    with env.connection.cursor() as cursor:
        cursor.execute("INSERT INTO images (user_id,image_name,img_path) VALUES (%s,'同内容别名',%s) RETURNING id",
                       (env.user.id, str(env.source)))
        second_image = cursor.fetchone()[0]
        cursor.execute("UPDATE inference_jobs SET created_at=created_at - interval '1 second' WHERE result_id=%s", (first,))
    second_request = {"image_id": second_image, "model_id": model["model_id"]}
    second = env.client.post("/api/identification-results", json=second_request)
    assert second.status_code == 202, second.text
    second_id = second.json()["data"]["result_id"]
    assert second_id != first
    assert env.client.post("/api/identification-results", json=second_request).json()["data"]["result_id"] == second_id

    queued = env.client.get("/api/tasks", params={"kind": "identification"}).json()["data"]["items"]
    assert {item["target"]["id"] for item in queued} == {first, second_id}
    assert all(item["status"] == "QUEUED" for item in queued)
    assert len({item["queue_position"] for item in queued}) == 1

    runtime = Containers()
    runtime.failure = "TIMEOUT" if comparison_first else None
    inference = worker(env, runtime)
    assert asyncio.run(inference.run_once())
    if comparison_first:
        failed = env.client.get("/api/tasks", params={"kind": "identification"}).json()["data"]["items"]
        assert all(item["failure_reason"] == "地物识别超时，请稍后重新识别" for item in failed)
    else:
        with env.connection.cursor() as cursor:
            cursor.execute("INSERT INTO images (user_id,image_name,img_path) VALUES (%s,'直接复用',%s) RETURNING id",
                           (env.user.id, str(env.source)))
            reused_image = cursor.fetchone()[0]
        reused = env.client.post("/api/identification-results", json={"image_id": reused_image, "model_id": model["model_id"]})
        assert reused.status_code == 200, reused.text
        listed = env.client.get("/api/tasks", params={"kind": "identification"}).json()["data"]["items"]
        assert {item["target"]["id"] for item in listed} == {first, second_id, reused.json()["data"]["result_id"]}
        assert all(item["status"] == "SUCCEEDED" for item in listed)
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT count(DISTINCT inference_job_id) FROM classification_results WHERE id IN (%s,%s)", (first, second_id))
        assert cursor.fetchone() == (1,)
        cursor.execute("""
            SELECT attempt.business_id, message.outcome FROM operation_notifications message
            JOIN personal_task_attempts attempt ON attempt.operation_id=message.operation_id
            WHERE message.operation_type='identification' ORDER BY message.id
        """)
        outcome = "failed" if comparison_first else "success"
        assert set(cursor.fetchall()) == {(first, outcome), (second_id, outcome)}
