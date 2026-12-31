from sqlalchemy.ext.asyncio import AsyncSession

from crud.history import unified
from schemas.history.contracts import HistoryMode
from services.change.mapping import mapping_status
from services.change.model_versions import comparison_versions


def _image_summary(snapshot: dict | None) -> dict:
    source = {} if snapshot is None else snapshot
    return {"name": source.get("name"), "capture_date": source.get("capture_date")}


async def list_unified_history(
    db: AsyncSession, user_id: int, *, mode: HistoryMode | None, page: int, page_size: int,
) -> dict:
    rows, total = await unified.list_unified_history(
        db, user_id, mode=mode, offset=(page - 1) * page_size, limit=page_size,
    )
    comparison_models = iter(await comparison_versions(db, [
        {"name": row.model_name, **(row.model or {})} for row in rows if row.mode == "classification"
    ]))
    items = []
    for row in rows:
        model = next(comparison_models) if row.mode == "classification" else None
        item = {
            "mode": row.mode,
            "result_id": row.classification_id if row.mode == "classification" else row.binary_id,
            "completed_at": row.completed_at.isoformat() if row.completed_at is not None else None,
            "result_status": "AVAILABLE" if row.available else "INCOMPLETE",
            "model_available": model is None or model["status"] == "CURRENT",
            "source": {
                "before": _image_summary(row.before), "after": _image_summary(row.after),
                "model": {"name": row.model_name},
            },
        }
        if model is not None:
            item["model"] = model
            item["mapping_status"] = mapping_status(row)
        items.append(item)
    return {"items": items, "total": total, "page": page, "page_size": page_size}
