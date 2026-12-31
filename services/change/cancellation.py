"""Check whether the complete comparison is still waiting for inference."""

from sqlalchemy.ext.asyncio import AsyncSession

from crud.inference import jobs as inference
from models.change_results import ChangeResult, has_saved_matrix
from models.inference_jobs import InferenceJob


def comparison_can_cancel(row: ChangeResult, before_job: InferenceJob | None, after_job: InferenceJob | None) -> bool:
    return (row.status == "PROCESSING" and row.before_result_id is None and row.after_result_id is None
            and before_job is not None and after_job is not None
            and before_job.can_cancel_queued and after_job.can_cancel_queued)


def comparison_can_stop(row: ChangeResult, *, can_cancel: bool) -> bool:
    return (row.status == "PROCESSING" and not can_cancel and not has_saved_matrix(row)
            and all("result_id" in row.submitted_inputs.get(period, {}) for period in ("before", "after")))


async def lock_stop_periods(db: AsyncSession, row: ChangeResult) -> tuple[dict[str, InferenceJob], bool]:
    """Freeze the completed periods and lock any remaining physical job once."""
    submitted = {period: row.submitted_inputs.get(period, {}) for period in ("before", "after")}
    progress = await inference.get_classification_progress(
        db, row.user_id, {selected["result_id"] for selected in submitted.values() if "result_id" in selected},
    )
    job_ids = {}
    ready = {}
    for period, selected in submitted.items():
        live = progress.get(selected.get("result_id"))
        if live is None or live.record is None or live.record.identity_sha256 != selected.get("identity_sha256"):
            continue
        if live.status == "SUCCEEDED":
            ready[period] = live.record
        elif (live.job is not None and (live.status == "PROCESSING" or live.job.cleanup_pending)
              and live.job_user_id == row.user_id
              and live.job_identity_sha256 == live.record.identity_sha256):
            job_ids[period] = live.job.id
    locked = await inference.lock_jobs(db, set(job_ids.values())) if job_ids else {}
    can_cancel = comparison_can_cancel(row, locked.get(job_ids.get("before", "")), locked.get(job_ids.get("after", "")))
    if not can_cancel:
        for period, record in ready.items():
            setattr(row, f"{period}_result_id", record.id)
            setattr(row, f"{period}_identity_sha256", record.identity_sha256)
    return locked, can_cancel


async def lock_queued_periods(db: AsyncSession, row: ChangeResult) -> list[InferenceJob]:
    submitted = [row.submitted_inputs.get(period, {}) for period in ("before", "after")]
    if any("result_id" not in period for period in submitted):
        return []
    progress = await inference.get_classification_progress(db, row.user_id, {period["result_id"] for period in submitted})
    job_ids = []
    for period in submitted:
        live = progress.get(period["result_id"])
        if (live is None or live.record is None or live.job is None or live.status != "PROCESSING"
                or live.job_user_id != row.user_id or live.job_identity_sha256 != period.get("identity_sha256")
                or live.record.identity_sha256 != live.job_identity_sha256):
            return []
        job_ids.append(live.job.id)
    before_id, after_id = job_ids
    locked = await inference.lock_jobs(db, set(job_ids))
    before, after = locked.get(before_id), locked.get(after_id)
    if not comparison_can_cancel(row, before, after):
        return []
    return list(locked.values())
