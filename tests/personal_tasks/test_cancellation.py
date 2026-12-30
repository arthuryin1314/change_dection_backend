import asyncio
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone
from os import environ
from shutil import copyfile
from uuid import uuid4

import pytest
from psycopg2 import sql
import rasterio

from tests.support.binary_change import BinaryContainers, TASKS, consumer, pair, register_binary, submit
from tests.support.inference import register, switch_owner, wait_for_blocked_request


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_queued_identification_cancellation_is_idempotent_and_allows_a_fresh_submission(inference_env):
    env = inference_env
    identification = register(env)
    endpoint = "/api/identification-results"
    payload = {"image_id": env.image_id, "model_id": identification["model_id"], "request_id": str(uuid4())}
    response = env.client.post(endpoint, json=payload)
    assert response.status_code == 202, response.text
    queued = response.json()["data"]
    task_path = f"/api/tasks/{queued['task_id']}"

    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [pool.submit(env.client.post, f"{task_path}/cancel", json={"expected_attempt_no": 1}) for _ in range(2)]
        cancellations = [request.result() for request in requests]
    assert [response.status_code for response in cancellations] == [200, 200]
    assert all(response.json()["data"] is None for response in cancellations)

    detail = env.client.get(task_path).json()["data"]
    assert (detail["status"], detail["can_cancel"]) == ("CANCELLED", False)
    assert [attempt["status"] for attempt in detail["attempts"]] == ["CANCELLED"]
    cancelled = env.client.get(f"{endpoint}/{queued['result_id']}").json()["data"]
    assert (cancelled["status"], cancelled["task_status"], cancelled["can_cancel"]) == ("CANCELLED", "CANCELLED", False)

    fresh_response = env.client.post(endpoint, json={**payload, "request_id": str(uuid4())})
    assert fresh_response.status_code == 202, fresh_response.text
    fresh = fresh_response.json()["data"]
    assert fresh["task_id"] != queued["task_id"]
    assert fresh["result_id"] != queued["result_id"]
    assert fresh["can_cancel"] is True
    assert env.client.get(task_path).json()["data"]["status"] == "CANCELLED"
    messages = env.client.get("/api/notifications").json()["data"]["items"]
    assert [item["outcome"] for item in messages] == ["cancelled"]


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_withdrawing_comparisons_keeps_shared_period_until_last_user_leaves(inference_env, monkeypatch):
    from services.change import submissions

    env = inference_env
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *_: None)
    dates = pair(env)
    middle = dates["after_image_id"]
    last_path = env.root / "last.tif"
    copyfile(env.source, last_path)
    with rasterio.open(last_path, "r+") as image:
        pixels = image.read()
        pixels[:, 0, 0] = 9
        image.write(pixels)
    with env.connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO images (user_id,image_name,img_path,capture_date) VALUES (%s,'第三期',%s,'2026-01-01') RETURNING id",
            (env.user.id, str(last_path)),
        )
        last = cursor.fetchone()[0]
    model_id = register(env)["model_id"]
    comparison_endpoint = "/api/change-results"
    first_payload = {**dates, "model_id": model_id, "request_id": str(uuid4())}
    second_payload = {**first_payload, "before_image_id": middle, "after_image_id": last, "request_id": str(uuid4())}
    first = env.client.post(comparison_endpoint, json=first_payload).json()["data"]
    second = env.client.post(comparison_endpoint, json=second_payload).json()["data"]
    single_payload = {"image_id": middle, "model_id": model_id, "request_id": str(uuid4())}
    single = env.client.post("/api/identification-results", json=single_payload).json()["data"]
    assert first["can_cancel"] is second["can_cancel"] is single["can_cancel"] is True
    with env.connection.cursor() as cursor:
        cursor.execute("""
            SELECT c.source_image_id,j.id FROM inference_jobs j JOIN classification_results c ON c.id=j.result_id
            WHERE j.status='QUEUED' ORDER BY j.created_at,j.id
        """)
        original_order = dict(cursor.fetchall())
    first_job, shared_job, last_job = (original_order[image_id] for image_id in (dates["before_image_id"], middle, last))
    confirmation = {"expected_attempt_no": 1}

    assert env.client.post(f"/api/tasks/{second['task_id']}/cancel", json=confirmation).status_code == 200
    old_second = env.client.get(f"{comparison_endpoint}/{second_payload['request_id']}").json()["data"]
    assert (old_second["status"], old_second["can_cancel"]) == ("CANCELLED", False)
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT id FROM inference_jobs WHERE status='QUEUED' ORDER BY created_at,id")
        assert [row[0] for row in cursor.fetchall()] == [job for job in original_order.values() if job != last_job]

    assert env.client.post(f"/api/tasks/{single['task_id']}/cancel", json=confirmation).status_code == 200
    new_single = env.client.post("/api/identification-results", json={**single_payload, "request_id": str(uuid4())}).json()["data"]
    assert new_single["task_id"] != single["task_id"] and new_single["result_id"] != single["result_id"]
    assert env.client.post(f"/api/tasks/{first['task_id']}/cancel", json=confirmation).status_code == 200
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT id,status FROM inference_jobs")
        assert dict(cursor.fetchall()) == {first_job: "CANCELLED", shared_job: "QUEUED", last_job: "CANCELLED"}
    assert env.client.post(f"/api/tasks/{new_single['task_id']}/cancel", json=confirmation).status_code == 200
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT COUNT(*) FROM inference_jobs WHERE status='QUEUED'")
        assert cursor.fetchone()[0] == 0

    renewed = env.client.post(comparison_endpoint, json={**second_payload, "request_id": str(uuid4())}).json()["data"]
    assert renewed["task_id"] != second["task_id"] and renewed["can_cancel"] is True
    assert env.client.get(f"{comparison_endpoint}/{second_payload['request_id']}").json()["data"]["status"] == "CANCELLED"


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_binary_cancellation_protects_attempt_identity_and_owner(inference_env):
    env = inference_env
    payload = {**pair(env), "model_id": register_binary(env)["model_id"], "request_id": str(uuid4())}
    queued = submit(env, payload)
    path = f"/api/tasks/{queued['personal_task_id']}/cancel"
    assert queued["can_cancel"] is True
    assert env.client.post(path, json={"expected_attempt_no": 2}).json()["code"] == 409
    assert env.client.get(f"{TASKS}/{queued['task_id']}").json()["data"]["status"] == "QUEUED"
    assert env.client.post(path, json={"expected_attempt_no": 1}).status_code == 200
    replay = submit(env, payload, code=200)
    assert (replay["status"], replay["can_cancel"], replay["retry_original_allowed"]) == ("CANCELLED", False, False)
    fresh = submit(env, {**payload, "request_id": str(uuid4())})
    assert fresh["personal_task_id"] != queued["personal_task_id"] and fresh["task_id"] != queued["task_id"]
    assert fresh["can_cancel"] is True
    switch_owner(env)
    assert env.client.post(path, json={"expected_attempt_no": 1}).status_code == 404


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_cancelling_a_binary_retry_withdraws_only_its_use_of_the_shared_computation(inference_env):
    env = inference_env
    payload = {**pair(env), "model_id": register_binary(env)["model_id"], "request_id": str(uuid4())}
    first = submit(env, payload)
    runtime = BinaryContainers()
    runtime.failure = "TIMEOUT"
    worker = consumer(env, runtime)
    assert asyncio.run(worker.run_once())
    other = submit(env, {**payload, "request_id": str(uuid4())})
    retry = env.client.post(f"{TASKS}/{first['task_id']}/retry", json={
        "request_id": str(uuid4()), "personal_task_id": first["personal_task_id"], "expected_attempt_no": 1,
    })
    assert retry.status_code == 202, retry.text
    shared = retry.json()["data"]
    assert (shared["task_id"], shared["attempt_no"], shared["can_cancel"]) == (other["task_id"], 2, True)
    task_path = f"/api/tasks/{first['personal_task_id']}"
    assert env.client.post(f"{task_path}/cancel", json={"expected_attempt_no": 1}).status_code == 409
    assert env.client.post(f"{task_path}/cancel", json={"expected_attempt_no": 2}).status_code == 200

    messages = env.client.get("/api/notifications").json()["data"]["items"]
    assert [message["outcome"] for message in messages] == ["cancelled", "failed"]
    original = env.client.get(f"{TASKS}/requests/{payload['request_id']}").json()["data"]
    assert (original["status"], original["can_cancel"]) == ("CANCELLED", False)
    retained = env.client.get(f"{TASKS}/{other['task_id']}").json()["data"]
    assert (retained["personal_task_id"], retained["status"], retained["can_cancel"]) == (other["personal_task_id"], "QUEUED", True)

    runtime.failure = None
    assert asyncio.run(worker.run_once())
    result_id = f"binary:{other['task_id']}"
    history = "/api/change-results/history/delete-preview"
    blocked = env.client.post(history, json={"result_ids": [result_id]})
    assert blocked.status_code == 200, blocked.text
    assert blocked.json()["data"]["excluded"] == [{"result_id": result_id, "reason": "CANCELLED_TASK", "references": []}]
    preview = env.client.post(f"{task_path}/removal-preview")
    assert preview.status_code == 200, preview.text
    removed = env.client.post(f"{task_path}/remove", json={"confirmation_token": preview.json()["data"]["confirmation_token"]})
    assert removed.status_code == 200, removed.text
    assert env.client.get(task_path).status_code == 404
    retained = env.client.get(f"{TASKS}/{other['task_id']}").json()["data"]
    assert (retained["personal_task_id"], retained["status"]) == (other["personal_task_id"], "SUCCEEDED")
    deletable = env.client.post(history, json={"result_ids": [result_id]})
    assert deletable.status_code == 200, deletable.text
    assert deletable.json()["data"]["deletable_ids"] == [result_id]


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
@pytest.mark.parametrize("claimed_status", ["RUNNING", "SUCCEEDED"])
def test_comparison_cancellation_loses_to_started_or_completed_period(inference_env, claimed_status, monkeypatch):
    import psycopg2

    from crud.inference.jobs import get_classification_job, start_job
    from services.change import submissions

    env = inference_env
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *_: None)
    payload = {**pair(env), "model_id": register(env)["model_id"], "request_id": str(uuid4())}
    endpoint = "/api/change-results"
    queued = env.client.post(endpoint, json=payload).json()["data"]
    assert queued["can_cancel"] is True
    path = f"/api/tasks/{queued['task_id']}/cancel"

    if claimed_status == "RUNNING":
        with env.connection.cursor() as cursor:
            cursor.execute("SELECT current_schema()")
            schema = cursor.fetchone()[0]
        dsn = environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
        with closing(psycopg2.connect(dsn)) as blocker:
            with blocker.cursor() as cursor:
                cursor.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
                cursor.execute("""
                    SELECT j.id FROM inference_jobs j JOIN classification_results c ON c.id=j.result_id
                    WHERE c.source_image_id=%s FOR UPDATE OF j
                """, (env.image_id,))
                job_id = cursor.fetchone()[0]
                cursor.execute("SELECT pg_backend_pid()")
                blocker_pid = cursor.fetchone()[0]
                with ThreadPoolExecutor(max_workers=1) as pool:
                    cancel = pool.submit(env.client.post, path, json={"expected_attempt_no": 1})
                    try:
                        wait_for_blocked_request(env, blocker_pid, cancel)
                        cursor.execute("UPDATE inference_jobs SET status='RUNNING',started_at=now() WHERE id=%s", (job_id,))
                        blocker.commit()
                    finally:
                        blocker.rollback()
                    assert cancel.result(timeout=5).status_code == 409
    else:
        async def complete_first_period():
            from crud.change.results import get_by_request
            from crud.identification.results import complete_inference_result, get_result_by_id

            async with env.sessions.begin() as db:
                change = await get_by_request(db, payload["request_id"], env.user.id)
                result_id = change.submitted_inputs["before"]["result_id"]
                job = await get_classification_job(db, result_id, lock=True)
                start_job(job, container_name="completed-period", worker_id="test", gpu_devices=["0"])
                job.record_success()
                row = await get_result_by_id(db, result_id, env.user.id)
                complete_inference_result(row, datetime.now(timezone.utc))

        asyncio.run(complete_first_period())
        assert env.client.post(path, json={"expected_attempt_no": 1}).status_code == 409

    progress = env.client.get(f"{endpoint}/{payload['request_id']}").json()["data"]
    assert progress["can_cancel"] is False
    assert progress["periods"]["before"]["task_status"] == claimed_status
    assert progress["periods"]["after"]["task_status"] == "QUEUED"


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_worker_recovery_keeps_started_tasks_out_of_queued_cancellation(inference_env, monkeypatch):
    from crud.binary_change.tasks import get_for_owner
    from crud.identification.results import get_result_by_id
    from crud.inference.jobs import get_classification_job, start_job
    from services.change import submissions

    env = inference_env
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *_: None)
    images = pair(env)
    model_id = register(env)["model_id"]
    single = env.client.post("/api/identification-results", json={"image_id": env.image_id, "model_id": model_id}).json()["data"]
    request_id = str(uuid4())
    comparison = env.client.post("/api/change-results", json={
        **images, "model_id": model_id, "request_id": request_id,
    }).json()["data"]
    binary = submit(env, {**images, "model_id": register_binary(env)["model_id"]})

    class MissingContainer(BinaryContainers):
        def engine_id(self):
            return "recovery-test-engine"

    recovering = consumer(env, MissingContainer())

    async def recover_interrupted_jobs():
        async with env.sessions.begin() as db:
            single_result = await get_result_by_id(db, single["result_id"], env.user.id)
            single_job = await get_classification_job(db, single["result_id"], lock=True)
            binary_result, binary_job = await get_for_owner(db, env.user.id, binary["task_id"], lock=True)
            for result, job in ((single_result, single_job), (binary_result, binary_job)):
                start_job(job, container_name=f"rs-infer-{uuid4().hex}", worker_id="interrupted", gpu_devices=["0"],
                          runtime_identity={"engine_id": "recovery-test-engine", "work_root": str(recovering.work_root),
                                            "user_id": env.user.id, "result_identity": result.identity_sha256})
            previous_starts = (single_job.started_at, binary_job.started_at)

        await recovering.recover()
        async with env.sessions() as db:
            resumed = (
                await get_classification_job(db, single["result_id"]),
                (await get_for_owner(db, env.user.id, binary["task_id"]))[1],
            )
            assert [job.status for job in resumed] == ["QUEUED", "QUEUED"]
            assert tuple(job.started_at for job in resumed) == previous_starts

    asyncio.run(recover_interrupted_jobs())
    for task_id, origin in (
        (single["task_id"], f"/api/identification-results/{single['result_id']}"),
        (binary["personal_task_id"], f"{TASKS}/{binary['task_id']}"),
        (comparison["task_id"], f"/api/change-results/{request_id}"),
    ):
        personal = f"/api/tasks/{task_id}"
        assert env.client.get(origin).json()["data"]["can_cancel"] is False
        assert env.client.get(personal).json()["data"]["can_cancel"] is False
        assert env.client.post(f"{personal}/cancel", json={"expected_attempt_no": 1}).status_code == 409
