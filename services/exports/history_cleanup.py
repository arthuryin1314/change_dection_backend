"""Withdraw derived work and freeze the files owned by the deleted history."""

import asyncio
from collections.abc import Sequence
from pathlib import Path
from typing import TypeVar

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from crud.accounts.users import get_user_by_id
from crud.exports import change_zip, pdf_reports, records
from models.change_zip_exports import ChangeZipExport
from models.exports import VectorExport
from models.pdf_report_exports import PdfReportExport
from schemas.exports.contracts import ExportSource, ExportStatus
from schemas.exports.pdf import PdfSource
from services.exports import artifacts, change_zip_artifacts, pdf_artifacts
from services.personal_tasks.export_withdrawals import Export, finish_export_withdrawal, withdraw_export
from services.resource import files


_ExportModel = TypeVar("_ExportModel", VectorExport, PdfReportExport, ChangeZipExport)


async def retire_exports(
    db: AsyncSession, user_id: int, sources: Sequence[tuple[ExportSource, Sequence[str | int]]],
    comparison_ids: Sequence[int], binary_ids: Sequence[str],
) -> None:
    for source, ids in sources:
        for vector, prior_status in await records.invalidate_results(db, user_id, source, ids):
            await _prepare_withdrawal(db, vector, prior_status, artifacts.directory(vector.id))
    thumbnail_scopes = set()
    pdf_sources: tuple[tuple[PdfSource, Sequence[str | int]], ...] = (
        ("classification_change", comparison_ids), ("binary_change", binary_ids),
    )
    for pdf_source, ids in pdf_sources:
        for report, prior_status in await pdf_reports.invalidate_results(db, user_id, pdf_source, ids):
            scope = pdf_artifacts.thumbnail_directory(report.user_id, report.source, report.result_id)
            await _prepare_withdrawal(db, report, prior_status, pdf_artifacts.directory(report.id),
                                      thumbnails=scope if scope not in thumbnail_scopes else None)
            thumbnail_scopes.add(scope)
    for archive, prior_status in await change_zip.invalidate_results(db, user_id, comparison_ids):
        await _prepare_withdrawal(db, archive, prior_status, change_zip_artifacts.product(archive.id).parent)


async def _prepare_withdrawal(
    db: AsyncSession, row: Export, prior_status: ExportStatus, directory: Path, *, thumbnails: Path | None = None,
) -> None:
    snapshot = {}
    if row.cleaned_at is None:
        snapshot["product"] = await asyncio.to_thread(files.snapshot_directory, directory)
    if thumbnails is not None:
        saved = await asyncio.to_thread(files.snapshot_directory, thumbnails)
        if any(saved.values()):
            snapshot["thumbnails"] = saved
    if snapshot:
        row.cleanup_snapshot, row.cleaned_at = snapshot, None
    if prior_status in ("queued", "running"):
        await withdraw_export(db, row, prior_status)


async def settle_withdrawal(
    sessions: async_sessionmaker[AsyncSession], model: type[_ExportModel], export_id: int, user_id: int,
) -> None:
    async with sessions.begin() as db:
        row = await db.get(model, export_id)
        if row is None or row.user_id != user_id or row.cleanup_snapshot is None:
            return
        if await get_user_by_id(db, user_id, lock=True) is None:
            return
        await finish_export_withdrawal(db, row)
