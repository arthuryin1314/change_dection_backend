from collections.abc import Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from crud.exports import change_zip, pdf_reports, records as vector_records
from schemas.exports.contracts import ExportSource
from schemas.history.contracts import HistoryDeletionImpact
from services.exports.legacy_pdf import affected_generations


async def deletion_impacts(
    db: AsyncSession, user_id: int, identification_ids: Sequence[str], comparison_ids: Sequence[int],
    binary_ids: Sequence[str], *, lock: bool,
) -> tuple[list[HistoryDeletionImpact], list[tuple]]:
    impacts: list[HistoryDeletionImpact] = []
    identities: list[tuple] = []
    export_sources: tuple[tuple[ExportSource, Sequence[str | int]], ...] = (
        ("identification", identification_ids), ("classification_change", comparison_ids), ("binary_change", binary_ids),
    )
    for source, ids in export_sources:
        for vector in await vector_records.deletion_scope(db, user_id, source, ids, lock=lock):
            result_id: str | int = vector.result_id
            if source == "binary_change":
                result_id = f"binary:{vector.result_id}"
            elif source == "classification_change":
                result_id = int(vector.result_id)
            impacts.append(dict(
                result_id=result_id, kind="vector_export",
                action="stop" if vector.status in vector_records.ACTIVE_STATUSES else "delete",
                id=vector.id, task_id=vector.task_id, status=vector.status, format=vector.format,
                name=vector.source_name, created_at=vector.created_at.isoformat(),
            ))
            identities.append((vector.source_key, vector.content_sha256, vector.content_mtime_ns))
    for report in await pdf_reports.deletion_scope(db, user_id, comparison_ids, binary_ids, lock=lock):
        result_id = f"binary:{report.result_id}" if report.source == "binary_change" else int(report.result_id)
        impact: HistoryDeletionImpact = dict(
            result_id=result_id, kind="pdf_report", action="stop" if report.status in pdf_reports.ACTIVE_STATUSES else "delete",
            id=report.id, task_id=report.task_id, status=report.status, name=report.source_name,
            operation=report.operation, unit=report.unit, created_at=report.created_at.isoformat(),
        )
        if report.generated_at is not None:
            impact["generated_at"] = report.generated_at.isoformat()
        impacts.append(impact)
        identities.append((report.version_key, report.content_sha256, report.content_mtime_ns))
    for package in await change_zip.deletion_scope(db, user_id, comparison_ids, lock=lock):
        impacts.append(dict(
            result_id=package.result_id, kind="change_zip", action="stop" if package.status in change_zip.ACTIVE_STATUSES else "delete",
            id=package.id, task_id=package.task_id, status=package.status, created_at=package.created_at.isoformat(),
        ))
        identities.append((package.source_key, package.content_sha256, package.content_mtime_ns))
    for generation in affected_generations(user_id, comparison_ids, binary_ids):
        result_id = (f"binary:{generation.result_id}" if generation.source == "binary_change"
                     else int(generation.result_id))
        impacts.append(dict(result_id=result_id, kind="pdf_report", action="stop", id=generation.id,
                            unit=generation.unit, status=generation.status))
    return impacts, identities
