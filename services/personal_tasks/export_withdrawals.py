from datetime import datetime, timezone
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from crud.personal_tasks import attempts
from models.change_zip_exports import ChangeZipExport
from models.exports import VectorExport
from models.pdf_report_exports import PdfReportExport
from models.personal_tasks import TaskKind
from schemas.exports.contracts import EXPORT_SOURCE_DELETED
from services.personal_tasks.attempts import finish_attempt
from services.personal_tasks.change_zip import zip_title
from services.personal_tasks.exports import export_title
from services.personal_tasks.pdf_reports import report_title


Export = VectorExport | PdfReportExport | ChangeZipExport


async def withdraw_export(db: AsyncSession, row: Export, prior_status: Literal["queued", "running"]) -> None:
    kind, title = _describe(row)
    owned = await attempts.get_owned_current_attempt(db, row.user_id, row.task_id)
    if owned is None:
        return
    task, attempt = owned
    if task.kind != kind or attempt.status != "PROCESSING":
        return
    reason = {"code": EXPORT_SOURCE_DELETED, "message": row.reason}
    if prior_status == "queued":
        await finish_attempt(db, attempt, task, "CANCELLED", row.updated_at, reason, title=title)
    else:
        attempt.status, attempt.stop_requested_at, attempt.failure = "STOPPING", row.updated_at, reason


async def finish_export_withdrawal(db: AsyncSession, row: Export) -> None:
    kind, title = _describe(row)
    owned = await attempts.get_owned_current_attempt(db, row.user_id, row.task_id)
    if owned is not None:
        task, attempt = owned
        if task.kind == kind and attempt.status == "STOPPING":
            await finish_attempt(db, attempt, task, "STOPPED", datetime.now(timezone.utc), attempt.failure, title=title)


def _describe(row: Export) -> tuple[TaskKind, str]:
    if isinstance(row, VectorExport):
        return "vector_export", export_title(row)
    if isinstance(row, PdfReportExport):
        return "pdf_report", report_title(row)
    return "change_zip", zip_title(row)
