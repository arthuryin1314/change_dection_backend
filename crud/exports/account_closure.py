from collections.abc import Collection, Mapping

from sqlalchemy import or_, select, tuple_
from sqlalchemy.ext.asyncio import AsyncSession

from crud.exports import change_zip, pdf_reports, records
from models.change_zip_exports import ChangeZipExport
from models.exports import VectorExport
from models.pdf_report_exports import PdfReportExport
from models.personal_tasks import PersonalTask, PersonalTaskAttempt


async def account_work(
    db: AsyncSession, user_id: int, downloading: Mapping[str, Collection[int]],
) -> list[tuple[str, int, int, bool]]:
    work: list[tuple[str, int, int, bool]] = []
    for kind, export, active_statuses in (
        ("vector_export", VectorExport, records.ACTIVE_STATUSES),
        ("pdf_report", PdfReportExport, pdf_reports.ACTIVE_STATUSES),
        ("change_zip", ChangeZipExport, change_zip.ACTIVE_STATUSES),
    ):
        active = export.status.in_(active_statuses)
        rows = await db.execute(select(export.id, export.task_id, active).where(
            export.user_id == user_id, or_(active, export.id.in_(downloading[kind])),
        ).order_by(export.id))
        work.extend((kind, export_id, task_id, generating) for export_id, task_id, generating in rows)
    return work


async def current_task_ids_for_results(
    db: AsyncSession, user_id: int, targets: Collection[tuple[str, str]],
) -> dict[tuple[str, str], int]:
    if not targets:
        return {}
    task, attempt = PersonalTask, PersonalTaskAttempt
    rows = await db.execute(select(task.kind, attempt.business_id, task.id).join(attempt).where(
        task.user_id == user_id, attempt.attempt_no == task.current_attempt_no,
        tuple_(task.kind, attempt.business_id).in_(targets),
    ))
    return {(kind, result_id): task_id for kind, result_id, task_id in rows}
