from sqlalchemy import BigInteger, JSON, String, cast, func, literal, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from models.binary_change_results import BinaryChangeResult
from models.change_results import ChangeResult, comparison_has_history, comparison_history_timestamp
from schemas.history.contracts import HistoryMode


async def list_unified_history(
    db: AsyncSession, user_id: int, *, mode: HistoryMode | None, offset: int, limit: int,
):
    comparison = select(
        literal("classification").label("mode"),
        ChangeResult.id.label("classification_id"),
        literal(None).label("binary_id"),
        comparison_history_timestamp().label("completed_at"),
        ChangeResult.before_snapshot["source"]["image"].label("before"),
        ChangeResult.after_snapshot["source"]["image"].label("after"),
        func.coalesce(
            ChangeResult.before_snapshot["source"]["model"]["name"].as_string(),
            ChangeResult.after_snapshot["source"]["model"]["name"].as_string(),
        ).label("model_name"),
        ChangeResult.submitted_inputs["model"].label("model"),
        (ChangeResult.calculated_at.is_not(None)
         & func.json_typeof(ChangeResult.matrix_m2).is_distinct_from("null")
         & ChangeResult.matrix_m2.is_not(None)).label("available"),
        ChangeResult.mapping_status,
        ChangeResult.status,
        ChangeResult.artifact_metadata,
    ).where(ChangeResult.user_id == user_id, comparison_has_history())
    binary = select(
        literal("binary").label("mode"),
        cast(literal(None), BigInteger).label("classification_id"),
        BinaryChangeResult.id.label("binary_id"),
        BinaryChangeResult.succeeded_at.label("completed_at"),
        BinaryChangeResult.inputs[0].label("before"),
        BinaryChangeResult.inputs[1].label("after"),
        BinaryChangeResult.model["name"].as_string().label("model_name"),
        cast(literal(None), JSON).label("model"),
        # A saved artifact has a checksum. Result reads validate the file itself.
        BinaryChangeResult.artifact["sha256"].as_string().is_not(None).label("available"),
        cast(literal(None), String).label("mapping_status"),
        cast(literal(None), String).label("status"),
        cast(literal(None), JSON).label("artifact_metadata"),
    ).where(
        BinaryChangeResult.user_id == user_id, BinaryChangeResult.succeeded_at.is_not(None),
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
