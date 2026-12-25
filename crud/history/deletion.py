from collections.abc import Collection, Iterable, Sequence

from sqlalchemy import ColumnElement, case, func, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.binary_change_results import BinaryChangeResult
from models.change_results import ChangeResult
from models.classification_results import ClassificationResult
from models.inference_jobs import InferenceJob


def _snapshot_name(period: str):
    snapshot = getattr(ChangeResult, f"{period}_snapshot")
    return func.coalesce(
        snapshot["source"]["image"]["name"].as_string(),
        ChangeResult.submitted_inputs["snapshot_metadata"][period]["name"].as_string(),
    )


async def list_identification_references(db: AsyncSession, result_ids: Collection[str | int]):
    before = ChangeResult.before_result_id
    after = ChangeResult.after_result_id
    processing: ColumnElement[bool] = ChangeResult.status == "PROCESSING"
    staged_before = case((processing, ChangeResult.submitted_inputs["before"]["result_id"].as_string()))
    staged_after = case((processing, ChangeResult.submitted_inputs["after"]["result_id"].as_string()))
    sources = (before, after, staged_before, staged_after)
    rows = await db.execute(select(
        ChangeResult.id, ChangeResult.user_id, *sources, _snapshot_name("before"), _snapshot_name("after"),
    ).where(
        ChangeResult.status.in_(("PROCESSING", "SUCCEEDED")),
        before.in_(result_ids) | after.in_(result_ids) | staged_before.in_(result_ids) | staged_after.in_(result_ids),
    ).order_by(ChangeResult.id))
    return rows.all()


async def list_owned_succeeded(
    db: AsyncSession, model: type[ClassificationResult] | type[ChangeResult], user_id: int,
    result_ids: Sequence[str | int], *, lock: bool,
) -> Sequence[ClassificationResult | ChangeResult]:
    statement = select(model).where(
        model.id.in_(result_ids), model.user_id == user_id, model.status == "SUCCEEDED",
    ).order_by(model.id)
    if lock:
        statement = statement.with_for_update()
    return (await db.scalars(statement)).all()


async def list_owned_succeeded_binary(
    db: AsyncSession, user_id: int, result_ids: list[str], *, lock: bool,
) -> Sequence[BinaryChangeResult]:
    statement = select(BinaryChangeResult).join(
        InferenceJob, InferenceJob.binary_result_id == BinaryChangeResult.id,
    ).where(
        BinaryChangeResult.id.in_(result_ids), BinaryChangeResult.user_id == user_id,
        InferenceJob.status == "SUCCEEDED",
    ).order_by(BinaryChangeResult.id)
    if lock:
        statement = statement.with_for_update(of=BinaryChangeResult)
    return (await db.scalars(statement)).all()


async def keep_shared_identification_jobs(db: AsyncSession, user_id: int, deleted_ids: Sequence[str]) -> None:
    # The job's primary record is a cascading FK. Move it before deleting that record.
    remaining = (
        select(ClassificationResult.id)
        .where(
            ClassificationResult.inference_job_id == InferenceJob.id,
            ClassificationResult.user_id == user_id,
            ClassificationResult.id.not_in(deleted_ids),
        )
        .order_by((ClassificationResult.status == "SUCCEEDED").desc(), ClassificationResult.id)
        .limit(1)
        .correlate(InferenceJob)
        .scalar_subquery()
    )
    await db.execute(
        update(InferenceJob).where(InferenceJob.result_id.in_(deleted_ids), remaining.is_not(None))
        .values(result_id=remaining)
    )


async def delete_results(
    db: AsyncSession, rows: Iterable[ClassificationResult | ChangeResult | BinaryChangeResult],
) -> None:
    for row in rows:
        await db.delete(row)
