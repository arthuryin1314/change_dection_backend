from sqlalchemy import BigInteger, cast, func, literal, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from crud.change.results import history_model_available_clause
from models.binary_change_results import BinaryChangeResult
from models.change_results import ChangeResult
from models.inference_jobs import InferenceJob
from schemas.change.status import SUCCEEDED
from schemas.history.contracts import HistoryMode


async def list_unified_history(
    db: AsyncSession, user_id: int, *, mode: HistoryMode | None, offset: int, limit: int,
):
    comparison = select(
        literal("classification").label("mode"),
        ChangeResult.id.label("classification_id"),
        literal(None).label("binary_id"),
        ChangeResult.completed_at,
        ChangeResult.before_snapshot["source"]["image"].label("before"),
        ChangeResult.after_snapshot["source"]["image"].label("after"),
        func.coalesce(
            ChangeResult.before_snapshot["source"]["model"]["name"].as_string(),
            ChangeResult.after_snapshot["source"]["model"]["name"].as_string(),
        ).label("model_name"),
        history_model_available_clause().label("model_available"),
        (ChangeResult.calculated_at.is_not(None)
         & func.json_typeof(ChangeResult.matrix_m2).is_distinct_from("null")
         & ChangeResult.matrix_m2.is_not(None)).label("available"),
    ).where(ChangeResult.user_id == user_id, ChangeResult.status == SUCCEEDED)
    binary = select(
        literal("binary").label("mode"),
        cast(literal(None), BigInteger).label("classification_id"),
        BinaryChangeResult.id.label("binary_id"),
        InferenceJob.finished_at.label("completed_at"),
        BinaryChangeResult.inputs[0].label("before"),
        BinaryChangeResult.inputs[1].label("after"),
        BinaryChangeResult.model["name"].as_string().label("model_name"),
        literal(True).label("model_available"),
        # A saved artifact has a checksum. Result reads validate the file itself.
        BinaryChangeResult.artifact["sha256"].as_string().is_not(None).label("available"),
    ).join(InferenceJob, InferenceJob.binary_result_id == BinaryChangeResult.id).where(
        BinaryChangeResult.user_id == user_id, InferenceJob.status == SUCCEEDED,
    )
    queries = {"classification": comparison, "binary": binary}
    results = (union_all(comparison, binary) if mode is None else queries[mode]).subquery()
    total = await db.scalar(select(func.count()).select_from(results))
    page = await db.execute(select(results).order_by(
        results.c.completed_at.desc().nulls_last(),
        results.c.mode,
        results.c.classification_id.desc(),
        results.c.binary_id.desc(),
    ).offset(offset).limit(limit))
    return page.mappings().all(), total
