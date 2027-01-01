from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from crud.exports.pdf_reports import SOURCE_DELETED
from crud.personal_tasks import attempts
from models.pdf_report_exports import PdfReportExport
from models.personal_tasks import TASK_TITLES
from services.personal_tasks.attempts import finish_attempt


UNIT_LABELS = {"ha": "公顷", "m2": "平方米", "km2": "平方公里"}
OPERATION_LABELS = {"initial": "报告", "update": "报告（更新版）", "rebuild": "报告（重建版）",
                    "retry": "报告（重试）", "reexport": "报告（到期重导）"}


def report_title(report: PdfReportExport) -> str:
    source_id = report.result_id if len(report.result_id) <= 12 else f"{report.result_id[:8]}…"
    source = report.source_name or f"成果 #{source_id}"
    return f"{TASK_TITLES[report.source]} · PDF {OPERATION_LABELS[report.operation]} · {source} · {UNIT_LABELS[report.unit]}"


async def record_report_outcome(db: AsyncSession, report: PdfReportExport, now: datetime) -> None:
    rows = await attempts.list_owned_task_attempts(db, report.user_id, report.task_id)
    if not rows:
        return
    task, attempt = rows[-1]
    if task.kind != "pdf_report" or attempt.status != "PROCESSING":
        return
    title = report_title(report)
    if report.status == "ready":
        await finish_attempt(db, attempt, task, "SUCCEEDED", now, None, title=title)
    else:
        message = report.reason or "PDF 报告生成失败，请重新导出。"
        deleted = report.reason == SOURCE_DELETED
        await finish_attempt(
            db, attempt, task, "CANCELLED" if deleted else "FAILED", now,
            {"code": "PDF_REPORT_DELETED" if deleted else "PDF_REPORT_FAILED", "message": message}, title=title,
        )
