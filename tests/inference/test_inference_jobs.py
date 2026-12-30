from datetime import datetime, timezone

import pytest

from models.inference_jobs import InferenceJob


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
