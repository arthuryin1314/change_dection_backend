import asyncio
from datetime import datetime, timezone

import pytest

from models.inference_jobs import InferenceJob
from tests.support.binary_change import pair
from tests.support.inference import register


@pytest.mark.parametrize(("code", "status"), [("OOM", "FAILED"), ("TIMEOUT", "TIMEOUT")])
def test_failed_job_holds_version_until_cleanup_then_rebinds_it_on_retry(code, status):
    job = InferenceJob(
        status="RUNNING", version_id=42, image_path="first.tif", started_at=datetime.now(timezone.utc),
    )
    failure = {"code": code, "message": "受控推理失败"}
    job.record_failure(failure, cleaned=False)
    assert job.status == status
    assert job.failure == failure
    assert job.cleanup_pending
    assert not job.can_retry
    assert job.finished_at is None
    assert job.version_id == 42

    job.finish_cleanup()
    assert job.status == status
    assert job.failure == failure
    assert not job.cleanup_pending
    assert job.can_retry
    assert job.finished_at is not None
    assert job.version_id is None

    job.requeue(version_id=42, image_path="replacement.tif")
    assert job.status == "QUEUED"
    assert not job.can_retry
    assert job.version_id == 42
    assert job.image_path == "replacement.tif"
    assert job.failure is None
    assert job.started_at is None
    assert job.finished_at is None


def test_recording_recovered_success_preserves_model_version():
    job = InferenceJob(status="FAILED", version_id=42)

    job.record_success()

    assert job.status == "SUCCEEDED"
    assert job.finished_at is not None
    assert job.version_id == 42


def test_cancelling_a_queued_job_releases_its_model_without_allowing_retry():
    job = InferenceJob(status="QUEUED", version_id=42)
    cancelled_at = datetime.now(timezone.utc)

    job.cancel_queued(cancelled_at)

    assert job.status == "CANCELLED"
    assert job.started_at is None
    assert job.finished_at == cancelled_at
    assert job.version_id is None
    assert not job.cleanup_pending
    assert not job.can_retry


@pytest.mark.postgres
@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_workers_do_not_bypass_a_locked_queue_head(inference_env):
    from crud.inference.jobs import get_classification_job, lock_next_queued_job, start_job

    env = inference_env
    image_ids = pair(env)
    model = register(env)
    result_ids = []
    for image_id in (image_ids["before_image_id"], image_ids["after_image_id"]):
        response = env.client.post("/api/identification-results", json={"image_id": image_id, "model_id": model["model_id"]})
        assert response.status_code == 202, response.text
        result_ids.append(response.json()["data"]["result_id"])

    async def claim_jobs():
        async with env.sessions.begin() as cancellation:
            # Cancellation must lock the shared job even when it will keep the job queued.
            locked = await get_classification_job(cancellation, result_ids[0], lock=True)
            assert locked is not None and locked.status == "QUEUED"
            async with env.sessions() as worker:
                assert await asyncio.wait_for(lock_next_queued_job(worker), timeout=5) is None

        async with env.sessions.begin() as first_worker:
            head = await lock_next_queued_job(first_worker)
            assert head is not None and head.result_id == result_ids[0]
            async with env.sessions() as second_worker:
                assert await asyncio.wait_for(lock_next_queued_job(second_worker), timeout=5) is None
            start_job(head, container_name="test-first", worker_id="worker-first", gpu_devices=["0"])

        async with env.sessions() as second_worker:
            next_job = await lock_next_queued_job(second_worker)
            assert next_job is not None and next_job.result_id == result_ids[1]

    asyncio.run(claim_jobs())
