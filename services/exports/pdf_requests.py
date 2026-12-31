import asyncio
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from crud.exports import pdf_reports
from models.pdf_report_exports import PdfReportExport
from models.users import User
from schemas.exports.pdf import PdfReportItem, PdfReportRequest, ReportMaterialChange, SubmitPdfReport
from services.binary_change.errors import BinaryTaskError
from services.change.errors import ChangeResultError
from services.change.report import ReportError
from services.exports import pdf_artifacts, storage
from services.exports.artifacts import ExportError
from services.exports.pdf_renderers import report_service
from services.exports.pdf_sources import ReportContext
from services.exports.requests import lock_account
from services.personal_tasks.attempts import accept_task
from services.resource.heavy_tasks import heavy_tasks


REPORT_ERRORS = (ReportError, ChangeResultError, BinaryTaskError)
_FIELD_LABELS = {
    "name": "影像名称", "capture_date": "拍摄日期", "satellite": "卫星",
    "resolution_x": "横向分辨率", "resolution_y": "纵向分辨率",
}


def source_error(error: ReportError | ChangeResultError | BinaryTaskError) -> ExportError:
    return ExportError(error.status, str(error), data=error.data)


def to_item(
    row: PdfReportExport, now: datetime, *, metadata: dict | None = None,
) -> PdfReportItem:
    status, phase, reason = row.status, row.phase, row.reason
    if status == "ready":
        assert row.expires_at is not None
        if row.expires_at <= now:
            status, phase, reason = "expired", "EXPIRED", pdf_reports.EXPIRED_REASON
    changes = []
    if metadata is not None and row.snapshot is not None:
        old = row.snapshot["metadata"]
        for period in ("before", "after"):
            for field, label in _FIELD_LABELS.items():
                before, after = old[period].get(field), metadata[period].get(field)
                if before != after:
                    changes.append(ReportMaterialChange(
                        period=period, field=field, label=label,
                        before=None if before is None else str(before),
                        after=None if after is None else str(after),
                    ))
    return PdfReportItem(
        id=row.id, task_id=row.task_id, source=row.source, result_id=row.result_id, unit=row.unit,
        status=status, phase=phase, progress=row.progress, reason=reason, expires_at=row.expires_at,
        generated_at=row.generated_at, size_bytes=row.size_bytes, material_changes=changes,
    )


async def current_item(
    row: PdfReportExport, now: datetime, *, metadata: dict | None = None,
) -> PdfReportItem:
    item = to_item(row, now, metadata=metadata)
    if item.status == "ready" and not await asyncio.to_thread(
        storage.product_matches, pdf_artifacts.product(row.id), row.size_bytes, row.content_mtime_ns,
    ):
        item.status, item.phase, item.reason = "unavailable", "UNAVAILABLE", pdf_artifacts.MISSING_PRODUCT
    return item


async def get_owned(
    db: AsyncSession, user_id: int, export_id: int, *, lock: bool = False, include_snapshot: bool = True,
) -> PdfReportExport:
    row = await pdf_reports.get_owned(db, user_id, export_id, lock=lock, include_snapshot=include_snapshot)
    if row is None:
        raise ExportError(404, "PDF 报告不存在或无权访问。")
    return row


async def detail_from_record(db: AsyncSession, row: PdfReportExport, now: datetime) -> PdfReportItem:
    if row.reason == pdf_reports.SOURCE_DELETED or not await pdf_reports.history_exists(
        db, row.user_id, row.source, row.result_id,
    ):
        item = to_item(row, now)
        item.status, item.phase, item.reason = "unavailable", "UNAVAILABLE", pdf_reports.SOURCE_DELETED
        return item
    service = report_service(row.source)
    try:
        context = await service.report_context(db, row.user_id, row.result_id)
    except REPORT_ERRORS:
        # Missing source data cannot revoke access to a completed report.
        return await current_item(row, now)
    return await current_item(row, now, metadata=context.metadata)


async def lookup(db: AsyncSession, user_id: int, request: PdfReportRequest) -> PdfReportItem | None:
    service = report_service(request.source)
    try:
        context = await service.report_context(db, user_id, request.result_id)
        row = await pdf_reports.latest(db, user_id, request, context.source_key)
        if row is not None:
            return await current_item(row, datetime.now(timezone.utc), metadata=context.metadata)
        await service.prepare_report(db, user_id, request.result_id, request.unit)
    except REPORT_ERRORS as exc:
        if await pdf_reports.history_exists(db, user_id, request.source, request.result_id):
            # Repairs or unreadable inputs must not hide an already delivered PDF.
            ready = await pdf_reports.latest(db, user_id, request, ready_only=True)
            if ready is not None:
                return await detail_from_record(db, ready, datetime.now(timezone.utc))
        raise source_error(exc) from exc
    return None


async def submit(db: AsyncSession, user: User, request: SubmitPdfReport) -> tuple[PdfReportItem, bool]:
    user_id, token_version = user.id, user.token_version
    service = report_service(request.source)
    captured = None
    captured_context: ReportContext | None = None
    verified_retry_id = None
    while True:
        await lock_account(db, user_id, token_version)
        now = datetime.now(timezone.utc)
        try:
            context = await service.report_context(db, user_id, request.result_id)
        except REPORT_ERRORS as exc:
            if await pdf_reports.history_exists(db, user_id, request.source, request.result_id):
                ready = await pdf_reports.latest(db, user_id, request, ready_only=True)
                if ready is not None:
                    return await detail_from_record(db, ready, now), False
            raise source_error(exc) from exc
        previous = await pdf_reports.latest(db, user_id, request, context.source_key)
        retry_id = None
        if previous is not None:
            item = await current_item(previous, now, metadata=context.metadata)
            if item.status not in ("failed", "expired") or request.retry_export_id != previous.id:
                return item, False
            retry_id = previous.id
        elif request.retry_export_id is not None:
            raise ExportError(409, "检测成果版本已变化，请重新查询报告。")
        if captured is not None and captured_context == context and verified_retry_id == retry_id:
            break

        snapshot = previous.snapshot if previous is not None else None
        await db.rollback()
        try:
            captured = await service.capture_report(db, user_id, request.result_id, request.unit, snapshot=snapshot)
            captured_context = await service.report_context(db, user_id, request.result_id)
            await db.rollback()
            if captured.source_key != captured_context.source_key:
                captured = None
                continue
            if snapshot is None and captured.snapshot["metadata"] != captured_context.metadata:
                captured = None
                continue
            async with heavy_tasks.slot("raster", user_id) as slot:
                await slot.run_sync(service.verify_captured_report, captured.snapshot)
        except REPORT_ERRORS as exc:
            raise source_error(exc) from exc
        verified_retry_id = retry_id

    attempt = await accept_task(db, user_id=user_id, kind="pdf_report", business_id="", now=now)
    attempt.business_id = str(attempt.task_id)
    row = PdfReportExport(
        user_id=user_id, task_id=attempt.task_id, source=request.source, unit=request.unit,
        result_id=request.result_id, source_key=captured.source_key,
        source_name=previous.source_name if previous is not None else captured.source_name,
        snapshot=captured.snapshot, status="queued", phase="QUEUED", progress=0, created_at=now, updated_at=now,
    )
    db.add(row)
    await db.flush()
    item = to_item(row, now, metadata=context.metadata)
    await db.commit()
    return item, True
