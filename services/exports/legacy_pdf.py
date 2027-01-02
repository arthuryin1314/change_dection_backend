from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from threading import Event
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import get_user_by_id
from crud.exports.pdf_reports import SOURCE_DELETED, history_exists
from schemas.exports.contracts import EXPORT_SOURCE_DELETED
from schemas.exports.pdf import PdfSource, ReportUnit
from services.exports import artifacts


def _source_deleted() -> artifacts.ExportError:
    return artifacts.ExportError(404, SOURCE_DELETED, error_code=EXPORT_SOURCE_DELETED)


@dataclass
class LegacyPdfGeneration:
    id: str
    user_id: int
    source: PdfSource
    result_id: str
    unit: ReportUnit
    status: str = "queued"
    stop: Event = field(default_factory=Event)

    def checkpoint(self, *_progress: object) -> None:
        if self.stop.is_set():
            raise _source_deleted()


# The synchronous compatibility routes share the single Web process and existing CPU slot.
_generations: dict[str, LegacyPdfGeneration] = {}


def account_generation_ids(user_id: int) -> list[str]:
    return [generation.id for generation in _generations.values() if generation.user_id == user_id]


def affected_generations(
    user_id: int, comparison_ids: Sequence[int], binary_ids: Sequence[str],
) -> list[LegacyPdfGeneration]:
    comparison = {str(result_id) for result_id in comparison_ids}
    binary = set(binary_ids)
    return [generation for generation in _generations.values() if generation.user_id == user_id
            and generation.result_id in (comparison if generation.source == "classification_change" else binary)]


@asynccontextmanager
async def track(
    db: AsyncSession, user_id: int, source: PdfSource, result_id: str, unit: ReportUnit,
    require_source: Callable[[], Awaitable[object]],
) -> AsyncIterator[LegacyPdfGeneration]:
    await get_user_by_id(db, user_id, lock=True)
    await require_source()
    generation = LegacyPdfGeneration(uuid4().hex, user_id, source, result_id, unit)
    _generations[generation.id] = generation
    try:
        await db.close()
        yield generation
        await get_user_by_id(db, user_id, lock=True)
        if not await history_exists(db, user_id, source, result_id):
            raise _source_deleted()
    except Exception:
        generation.checkpoint()
        raise
    finally:
        del _generations[generation.id]
