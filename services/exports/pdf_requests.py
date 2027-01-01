import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone

from sqlalchemy.ext.asyncio import AsyncSession

from crud.exports import pdf_reports
from models.pdf_report_exports import PdfReportExport
from models.users import User
from schemas.exports.pdf import PdfOperation, PdfReportItem, PdfReportRequest, SubmitPdfReport
from services.binary_change.errors import BinaryTaskError
from services.change.errors import ChangeResultError
from services.change.report import ReportError
from services.exports import pdf_artifacts, pdf_materials, storage
from services.exports.artifacts import ExportError
from services.exports.pdf_renderers import report_service
from services.exports.pdf_sources import ReportCapture, ReportContext
from services.exports.requests import lock_account
from services.exports.sources import fingerprint
from services.personal_tasks.attempts import accept_task
from services.resource.heavy_tasks import heavy_tasks


REPORT_ERRORS = (ReportError, ChangeResultError, BinaryTaskError)


@dataclass(frozen=True)
class ReportAdmission:
    operation: PdfOperation = "initial"
    base_export_id: int | None = None
    version_key: str | None = None
    snapshot: dict | None = None
    source_name: str | None = None


def source_error(error: ReportError | ChangeResultError | BinaryTaskError) -> ExportError:
    return ExportError(error.status, str(error), data=error.data)


def to_item(row: PdfReportExport, now: datetime) -> PdfReportItem:
    status, phase, reason = row.status, row.phase, row.reason
    if status == "ready":
        assert row.expires_at is not None
        if row.expires_at <= now:
            status, phase, reason = "expired", "EXPIRED", pdf_reports.EXPIRED_REASON
    return PdfReportItem(
        id=row.id, task_id=row.task_id, source=row.source, result_id=row.result_id, unit=row.unit,
        status=status, phase=phase, progress=row.progress, reason=reason, expires_at=row.expires_at,
        generated_at=row.generated_at, size_bytes=row.size_bytes, operation=row.operation,
        base_export_id=row.base_export_id, can_rebuild=reason == pdf_artifacts.MISSING_PRODUCT,
    )


async def current_item(row: PdfReportExport, now: datetime) -> PdfReportItem:
    item = to_item(row, now)
    if item.status == "ready" and not await asyncio.to_thread(
        storage.product_matches, pdf_artifacts.product(row.id), row.size_bytes, row.content_mtime_ns,
    ):
        item.status, item.phase, item.reason = "unavailable", "UNAVAILABLE", pdf_artifacts.MISSING_PRODUCT
        item.can_rebuild = True
    return item


def _add_materials(item: PdfReportItem, row: PdfReportExport, context: ReportContext | None) -> PdfReportItem:
    if row.snapshot is not None:
        old = pdf_materials.displayed_materials(row.source, row.snapshot["metadata"])
        item.snapshot_revision = pdf_materials.revision(row.source_key, old)
        if context is not None:
            current = pdf_materials.displayed_materials(row.source, context.metadata)
            item.material_changes = pdf_materials.describe_changes(old, current)
            if item.material_changes:
                item.materials_revision = pdf_materials.revision(context.source_key, current)
    return item


async def _version_item(row: PdfReportExport, now: datetime, context: ReportContext | None) -> PdfReportItem:
    return _add_materials(await current_item(row, now), row, context)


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
        item.can_rebuild = False
        return item
    request = PdfReportRequest(source=row.source, result_id=row.result_id, unit=row.unit)
    return await _version_item(row, now, await _available_context(db, row.user_id, request))


async def _available_context(db: AsyncSession, user_id: int, request: PdfReportRequest) -> ReportContext | None:
    try:
        return await report_service(request.source).report_context(db, user_id, request.result_id)
    except REPORT_ERRORS:
        # Missing source data cannot revoke access to a completed report.
        return None


async def list_versions(db: AsyncSession, user_id: int, request: PdfReportRequest) -> list[PdfReportItem]:
    if not await pdf_reports.history_exists(db, user_id, request.source, request.result_id):
        raise ExportError(404, "检测历史不存在或无权访问。")
    rows = await pdf_reports.list_versions(db, user_id, request)
    if not rows:
        return []
    context = await _available_context(db, user_id, request)
    now = datetime.now(timezone.utc)
    return [await _version_item(row, now, context) for row in rows]


async def lookup(db: AsyncSession, user_id: int, request: PdfReportRequest) -> PdfReportItem | None:
    service = report_service(request.source)
    try:
        context = await service.report_context(db, user_id, request.result_id)
        row = await pdf_reports.latest(db, user_id, request, context.source_key)
        if row is not None:
            return await _version_item(row, datetime.now(timezone.utc), context)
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
    captured: ReportCapture | None = None
    verified: ReportAdmission | None = None
    while True:
        await lock_account(db, user_id, token_version)
        now = datetime.now(timezone.utc)
        try:
            context = await service.report_context(db, user_id, request.result_id,
                                                   lock_metadata=request.operation == "update")
        except REPORT_ERRORS as exc:
            if request.operation is None and request.retry_export_id is None and await pdf_reports.history_exists(
                db, user_id, request.source, request.result_id,
            ):
                ready = await pdf_reports.latest(db, user_id, request, ready_only=True)
                if ready is not None:
                    return await detail_from_record(db, ready, now), False
            raise source_error(exc) from exc

        selection = await _select_request(db, user_id, request, now, context)
        if isinstance(selection, PdfReportItem):
            return selection, False
        snapshot = selection.snapshot
        if (captured is not None and selection == verified and captured.source_key == context.source_key
                and (snapshot is not None or captured.snapshot["metadata"] == context.metadata)):
            return await _register(db, user_id, request, now, captured, context, selection)

        await db.rollback()
        try:
            captured = await service.capture_report(db, user_id, request.result_id, request.unit, snapshot=snapshot)
            if request.operation == "update":
                displayed = pdf_materials.displayed_materials(request.source, captured.snapshot["metadata"])
                if pdf_materials.revision(captured.source_key, displayed) != request.materials_revision:
                    raise _materials_changed()
            await db.rollback()
            async with heavy_tasks.slot("raster", user_id) as slot:
                await slot.run_sync(service.verify_captured_report, captured.snapshot)
        except REPORT_ERRORS as exc:
            raise source_error(exc) from exc
        verified = selection


async def _select_request(
    db: AsyncSession, user_id: int, request: SubmitPdfReport, now: datetime, context: ReportContext,
) -> PdfReportItem | ReportAdmission:
    if request.operation == "update":
        return await _select_update(db, user_id, request, now, context)
    base_id = request.base_export_id if request.operation == "rebuild" else request.retry_export_id
    if base_id is None:
        previous = await pdf_reports.latest(db, user_id, request, context.source_key)
        return ReportAdmission() if previous is None else await _version_item(previous, now, context)

    base = await _base_report(db, user_id, request, base_id)
    base_item = await _version_item(base, now, context)
    operation: PdfOperation
    if request.operation == "rebuild":
        if not base_item.can_rebuild:
            raise ExportError(409, "仅可重建已确认丢失或损坏的报告。", data={"error_code": "REPORT_REBUILD_UNAVAILABLE"})
        operation, key = "rebuild", fingerprint("rebuild", base.id)
    else:
        if base_item.status not in ("failed", "expired"):
            return base_item
        operation = "retry" if base_item.status == "failed" else "reexport"
        key = base.version_key or fingerprint("initial", base.id)
    existing = await pdf_reports.latest_version(db, user_id, request, key)
    if existing is not None and existing.id > base.id:
        return await _version_item(existing, now, context)
    return ReportAdmission(operation, base.id, key, base.snapshot, base.source_name)


async def _select_update(
    db: AsyncSession, user_id: int, request: SubmitPdfReport, now: datetime, context: ReportContext,
) -> PdfReportItem | ReportAdmission:
    assert request.base_export_id is not None
    base = await _base_report(db, user_id, request, request.base_export_id)
    assert base.snapshot is not None
    current = pdf_materials.displayed_materials(request.source, context.metadata)
    confirmed = pdf_materials.revision(context.source_key, current)
    if confirmed != request.materials_revision:
        raise _materials_changed()
    old = pdf_materials.displayed_materials(request.source, base.snapshot["metadata"])
    if old == current:
        raise ExportError(409, "报告显示的影像资料没有变化。", data={"error_code": "REPORT_MATERIALS_UNCHANGED"})

    version_key = fingerprint("update", confirmed)
    attempt = None
    for row in await pdf_reports.list_versions(db, user_id, request, source_key=context.source_key):
        if row.snapshot is None or pdf_materials.displayed_materials(request.source, row.snapshot["metadata"]) != current:
            continue
        item = await _version_item(row, now, context)
        same_update = row.version_key == version_key
        if item.status == "ready" or (same_update and item.status in ("queued", "running")):
            return item
        if attempt is None and same_update:
            attempt = item
    if attempt is not None:
        return attempt
    return ReportAdmission("update", base.id, version_key)


async def _base_report(db: AsyncSession, user_id: int, request: PdfReportRequest, export_id: int) -> PdfReportExport:
    row = await get_owned(db, user_id, export_id, lock=True)
    if (row.source, row.result_id, row.unit) != (request.source, request.result_id, request.unit):
        raise ExportError(404, "PDF 报告不存在或无权访问。")
    if not await pdf_reports.history_exists(db, user_id, request.source, request.result_id):
        raise ExportError(404, pdf_reports.SOURCE_DELETED)
    if row.snapshot is None:
        raise ExportError(409, "缺少原报告的资料快照。", data={
            "error_code": "REPORT_ITEMS_MISSING", "missing_items": [{"resource": "report_snapshot"}],
        })
    return row


def _materials_changed() -> ExportError:
    return ExportError(409, "影像资料已再次变化，请刷新差异并重新确认。", data={"error_code": "REPORT_MATERIALS_CHANGED"})


async def _register(
    db: AsyncSession, user_id: int, request: PdfReportRequest, now: datetime, captured: ReportCapture,
    context: ReportContext, selection: ReportAdmission,
) -> tuple[PdfReportItem, bool]:
    attempt = await accept_task(db, user_id=user_id, kind="pdf_report", business_id="", now=now)
    attempt.business_id = str(attempt.task_id)
    row = PdfReportExport(
        user_id=user_id, task_id=attempt.task_id, source=request.source, unit=request.unit,
        result_id=request.result_id, source_key=captured.source_key,
        source_name=captured.source_name if selection.snapshot is None else selection.source_name,
        operation=selection.operation, base_export_id=selection.base_export_id, version_key=selection.version_key,
        snapshot=captured.snapshot, status="queued", phase="QUEUED", progress=0, created_at=now, updated_at=now,
    )
    db.add(row)
    await db.flush()
    item = _add_materials(to_item(row, now), row, context)
    await db.commit()
    return item, True
