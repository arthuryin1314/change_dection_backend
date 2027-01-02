from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from models.binary_change_results import BinaryChangeResult
from models.change_results import ChangeResult
from models.change_zip_exports import ChangeZipExport
from models.classification_results import ClassificationResult
from models.exports import VectorExport
from models.pdf_report_exports import PdfReportExport
from models.personal_tasks import PersonalTask


async def owned_scope(db: AsyncSession, user_id: int) -> dict[str, list[tuple]]:
    """Include version identities where another operation can add work to the same result."""
    return {
        "identifications": [tuple(row) for row in await db.execute(select(
            ClassificationResult.id, ClassificationResult.completed_at, ClassificationResult.classes_path,
            ClassificationResult.valid_mask_path,
        ).where(ClassificationResult.user_id == user_id).order_by(ClassificationResult.id))],
        "comparisons": [tuple(row) for row in await db.execute(select(
            ChangeResult.id, ChangeResult.mapping_attempt_id, ChangeResult.completed_at,
        ).where(ChangeResult.user_id == user_id).order_by(ChangeResult.id))],
        "binary_results": [tuple(row) for row in await db.execute(select(
            BinaryChangeResult.id, BinaryChangeResult.succeeded_at,
        ).where(BinaryChangeResult.user_id == user_id).order_by(BinaryChangeResult.id))],
        "vector_exports": await _owned_export_ids(db, VectorExport, user_id),
        "pdf_reports": await _owned_export_ids(db, PdfReportExport, user_id),
        "change_zips": await _owned_export_ids(db, ChangeZipExport, user_id),
        "tasks": [tuple(row) for row in await db.execute(select(
            PersonalTask.id, PersonalTask.current_attempt_no,
        ).where(PersonalTask.user_id == user_id).order_by(PersonalTask.id))],
    }


async def _owned_export_ids(
    db: AsyncSession, model: type[VectorExport] | type[PdfReportExport] | type[ChangeZipExport], user_id: int,
) -> list[tuple]:
    return [(record_id,) for record_id in await db.scalars(select(model.id).where(
        model.user_id == user_id,
    ).order_by(model.id))]
