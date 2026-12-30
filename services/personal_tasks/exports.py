"""Track vector export attempts in personal tasks and notifications."""

from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from crud.personal_tasks import attempts
from models.exports import VectorExport
from models.personal_tasks import TASK_TITLES
from services.personal_tasks.attempts import accept_task, finish_attempt


def export_title(export: VectorExport) -> str:
    format_name = "GeoPackage" if export.format == "gpkg" else "Shapefile"
    short_id = f"{export.result_id[:8]}…" if len(export.result_id) > 12 else export.result_id
    source = export.source_name or f"成果 #{short_id}"
    return f"{TASK_TITLES[export.source]} · 矢量导出 · {source} · {format_name}"


async def accept_export_task(db: AsyncSession, *, user_id: int, now: datetime) -> int:
    attempt = await accept_task(db, user_id=user_id, kind="vector_export", business_id="", now=now)
    attempt.business_id = str(attempt.task_id)
    return attempt.task_id


async def record_export_outcome(db: AsyncSession, export: VectorExport, now: datetime) -> None:
    if export.status not in ("ready", "failed", "unavailable"):
        return
    # Export transitions and terminal messages are committed together by callers holding the account lock.
    rows = await attempts.list_owned_task_attempts(db, export.user_id, export.task_id)
    if not rows:
        return
    task, attempt = rows[-1]
    if task.kind != "vector_export" or attempt.status != "PROCESSING":
        return
    if export.status == "ready":
        await finish_attempt(db, attempt, task, "SUCCEEDED", now, None, title=export_title(export))
    else:
        message = export.reason or "矢量导出失败，请重新申请"
        await finish_attempt(
            db, attempt, task, "FAILED", now, {"code": "VECTOR_EXPORT_FAILED", "message": message},
            title=export_title(export),
        )
