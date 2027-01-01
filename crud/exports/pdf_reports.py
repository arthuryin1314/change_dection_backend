from collections.abc import Collection, Sequence
from datetime import datetime, timezone

from sqlalchemy import and_, delete, exists, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import undefer

from crud.exports.records import ACTIVE_STATUSES
from models.binary_change_results import BinaryChangeResult
from models.change_results import ChangeResult, comparison_has_history
from models.pdf_report_exports import PdfReportExport
from models.users import User
from schemas.exports.contracts import ExportStatus
from schemas.exports.pdf import PdfReportRequest, PdfSource


EXPIRED_REASON = "PDF 报告已超过 24 小时，可按原资料重新导出。"
SOURCE_DELETED = "原检测历史已删除，PDF 报告不可查看或下载。"


async def history_exists(db: AsyncSession, user_id: int, source: PdfSource, result_id: str) -> bool:
    if source == "classification_change":
        present = exists().where(
            ChangeResult.id == int(result_id), ChangeResult.user_id == user_id, comparison_has_history(),
        )
    else:
        present = exists().where(
            BinaryChangeResult.id == result_id, BinaryChangeResult.user_id == user_id,
            BinaryChangeResult.succeeded_at.is_not(None),
        )
    return await db.scalar(select(present)) is True


async def get_owned(
    db: AsyncSession, user_id: int, export_id: int, *, lock: bool = False, include_snapshot: bool = True,
) -> PdfReportExport | None:
    query = select(PdfReportExport).where(PdfReportExport.id == export_id, PdfReportExport.user_id == user_id)
    if include_snapshot:
        query = query.options(undefer(PdfReportExport.snapshot))
    return await db.scalar(query.with_for_update().execution_options(populate_existing=True) if lock else query)


def _by_scope(user_id: int, request: PdfReportRequest):
    return select(PdfReportExport).options(undefer(PdfReportExport.snapshot)).where(
        PdfReportExport.user_id == user_id, PdfReportExport.source == request.source,
        PdfReportExport.result_id == request.result_id, PdfReportExport.unit == request.unit,
    ).order_by(PdfReportExport.id.desc())


async def latest(
    db: AsyncSession, user_id: int, request: PdfReportRequest, source_key: str | None = None, *, ready_only: bool = False,
) -> PdfReportExport | None:
    query = _by_scope(user_id, request)
    if source_key is not None:
        query = query.where(PdfReportExport.source_key == source_key)
    if ready_only:
        query = query.where(PdfReportExport.status == "ready", PdfReportExport.expires_at > datetime.now(timezone.utc))
    return await db.scalar(query.limit(1))


async def list_versions(
    db: AsyncSession, user_id: int, request: PdfReportRequest, *, source_key: str | None = None,
    ready_at: datetime | None = None,
) -> Sequence[PdfReportExport]:
    query = _by_scope(user_id, request)
    if source_key is not None:
        query = query.where(PdfReportExport.source_key == source_key)
    if ready_at is not None:
        query = query.where(PdfReportExport.status == "ready", PdfReportExport.expires_at > ready_at)
    return (await db.scalars(query)).all()


async def latest_version(db: AsyncSession, user_id: int, request: PdfReportRequest, key: str) -> PdfReportExport | None:
    return await db.scalar(_by_scope(user_id, request).where(PdfReportExport.version_key == key).limit(1))


async def has_active_reports(db: AsyncSession, user_id: int) -> bool:
    return await db.scalar(select(exists().where(
        PdfReportExport.user_id == user_id, PdfReportExport.status.in_(ACTIVE_STATUSES),
    ))) is True


async def get_for_task(db: AsyncSession, user_id: int, task_id: int) -> PdfReportExport | None:
    return await db.scalar(select(PdfReportExport).where(
        PdfReportExport.user_id == user_id, PdfReportExport.task_id == task_id,
    ))


def _results_filter(user_id: int, source: PdfSource, result_ids: Collection[str | int]):
    return (PdfReportExport.user_id == user_id, PdfReportExport.source == source,
            PdfReportExport.result_id.in_([str(result_id) for result_id in result_ids]))


async def deletion_scope(
    db: AsyncSession, user_id: int, classification_ids: Sequence[int], binary_ids: Sequence[str], *, lock: bool,
) -> list[PdfReportExport]:
    sources = []
    if classification_ids:
        sources.append(_results_filter(user_id, "classification_change", classification_ids))
    if binary_ids:
        sources.append(_results_filter(user_id, "binary_change", binary_ids))
    if not sources:
        return []
    query = select(PdfReportExport).where(
        or_(*(and_(*filters) for filters in sources)),
        PdfReportExport.status.in_(ACTIVE_STATUSES)
        | (PdfReportExport.cleaned_at.is_(None)
           & ((PdfReportExport.status == "ready") | PdfReportExport.generated_at.is_not(None))),
    ).order_by(PdfReportExport.id)
    return list(await db.scalars(query.with_for_update() if lock else query))


async def invalidate_results(
    db: AsyncSession, user_id: int, source: PdfSource, result_ids: Collection[str | int],
) -> list[tuple[PdfReportExport, ExportStatus]]:
    if not result_ids:
        return []
    rows = await db.scalars(select(PdfReportExport).where(*_results_filter(user_id, source, result_ids)).with_for_update())
    now = datetime.now(timezone.utc)
    retired = []
    for row in rows:
        retired.append((row, row.status))
        _mark_deleted(row, now)
    return retired


def _mark_deleted(row: PdfReportExport, now: datetime) -> None:
    row.status, row.phase, row.reason = "unavailable", "UNAVAILABLE", SOURCE_DELETED
    row.updated_at, row.snapshot = now, None


async def invalidate_user(db: AsyncSession, user_id: int) -> None:
    await db.execute(update(PdfReportExport).where(PdfReportExport.user_id == user_id).values(
        status="unavailable", phase="UNAVAILABLE", reason=SOURCE_DELETED, source_name=None,
        snapshot=None, cleaned_at=None, updated_at=datetime.now(timezone.utc),
    ))


async def next_pending(
    db: AsyncSession, reserved: Sequence[int],
) -> tuple[int, int, PdfSource, str] | None:
    row = (await db.execute(select(
        PdfReportExport.id, PdfReportExport.user_id, PdfReportExport.source, PdfReportExport.result_id,
    ).where(PdfReportExport.status.in_(ACTIVE_STATUSES), PdfReportExport.id.not_in(reserved))
                            .order_by(PdfReportExport.id).limit(1))).one_or_none()
    return None if row is None else (row.id, row.user_id, row.source, row.result_id)


async def requeue_interrupted(db: AsyncSession, now: datetime) -> None:
    await db.execute(update(PdfReportExport).where(PdfReportExport.status == "running").values(
        status="queued", phase="QUEUED", progress=0, updated_at=now,
    ))


async def pending_thumbnail_scopes(db: AsyncSession) -> list[tuple[int, PdfSource, str]]:
    rows = await db.execute(select(PdfReportExport.user_id, PdfReportExport.source, PdfReportExport.result_id)
                            .where(PdfReportExport.status.in_(ACTIVE_STATUSES)).distinct())
    return [(user_id, source, result_id) for user_id, source, result_id in rows]


async def update_stage(db: AsyncSession, export_id: int, progress: int, phase: str, now: datetime) -> bool:
    updated = await db.scalar(update(PdfReportExport).where(
        PdfReportExport.id == export_id, PdfReportExport.status == "running",
    ).values(progress=progress, phase=phase, updated_at=now).returning(PdfReportExport.id))
    return updated is not None


async def expire_ready(db: AsyncSession, now: datetime) -> None:
    await db.execute(update(PdfReportExport).where(
        PdfReportExport.status == "ready", PdfReportExport.expires_at <= now,
    ).values(status="expired", phase="EXPIRED", reason=EXPIRED_REASON, updated_at=now))


async def needing_cleanup(db: AsyncSession) -> list[PdfReportExport]:
    return list(await db.scalars(select(PdfReportExport).where(
        PdfReportExport.cleaned_at.is_(None), PdfReportExport.status.in_(("failed", "expired", "unavailable")),
    ).order_by(PdfReportExport.id)))


async def record_cleaned(
    db: AsyncSession, products: Sequence[tuple[int, str, str | None]], now: datetime,
) -> None:
    await db.execute(update(PdfReportExport).where(or_(*(
        and_(PdfReportExport.id == export_id, PdfReportExport.status == status,
             PdfReportExport.reason.is_not_distinct_from(reason))
        for export_id, status, reason in products
    ))).values(cleaned_at=now, cleanup_snapshot=None))


async def remove_orphan_records(db: AsyncSession) -> None:
    await db.execute(delete(PdfReportExport).where(
        PdfReportExport.cleaned_at.is_not(None), ~exists(select(User.id).where(User.id == PdfReportExport.user_id)),
    ))
