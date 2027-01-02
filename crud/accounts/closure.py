from collections import defaultdict

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from crud.binary_change.tasks import unfinished_result_and_repair_ids
from crud.change.results import list_classification_sources_in_use, unfinished_comparison_and_mapping_ids
from crud.identification.results import unfinished_result_ids
from models.binary_change_results import BinaryChangeResult
from models.change_results import ChangeResult
from models.change_zip_exports import ChangeZipExport
from models.classification_results import ClassificationResult
from models.exports import VectorExport
from models.pdf_report_exports import PdfReportExport
from models.personal_tasks import PersonalTask, PersonalTaskAttempt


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


async def unfinished_inference_and_comparisons(
    db: AsyncSession, user_id: int,
) -> dict[str, list[int | None]]:
    """Link blocking work to its personal task when the work has an entry in the task center."""
    working = ("PROCESSING", "STOPPING")
    identifications = await unfinished_result_ids(db, user_id)
    binaries, repairs = await unfinished_result_and_repair_ids(db, user_id)
    comparisons, mappings = await unfinished_comparison_and_mapping_ids(db, user_id)
    result_ids = {
        "identification": identifications,
        "binary_change": binaries,
        "classification_change": [str(result_id) for result_id in comparisons],
        "classification_mapping": [str(result_id) for result_id in mappings],
    }
    tasks = await db.execute(select(
        PersonalTask.kind, PersonalTaskAttempt.business_id, PersonalTask.id, PersonalTaskAttempt.status,
    ).join(
        PersonalTaskAttempt, PersonalTaskAttempt.task_id == PersonalTask.id,
    ).where(
        PersonalTask.user_id == user_id, PersonalTask.current_attempt_no == PersonalTaskAttempt.attempt_no,
        PersonalTask.kind.in_(("identification", "binary_change", "classification_change", "binary_repair")),
    ))
    task_ids: dict[tuple[str, str], list[int]] = defaultdict(list)
    active_tasks: dict[str, set[int]] = defaultdict(set)
    for kind, business_id, task_id, status in tasks:
        task_ids[kind, business_id].append(task_id)
        if status in working:
            active_tasks[kind].add(task_id)

    unlinked = {result_id for result_id in identifications if ("identification", result_id) not in task_ids}
    if comparisons and unlinked:
        staged = await list_classification_sources_in_use(db, user_id, unlinked, processing_only=True)
        result_ids["identification"] = [result_id for result_id in identifications if result_id not in staged]

    blockers: dict[str, list[int | None]] = {}
    for kind, ids in result_ids.items():
        task_kind = "classification_change" if kind == "classification_mapping" else kind
        blocked_tasks = [task for identity in ids for task in task_ids.get((task_kind, identity), [None])]
        if blocked_tasks:
            blockers[kind] = blocked_tasks

    if repairs:
        blockers["binary_repair"] = repairs
    for kind, active_task_ids in active_tasks.items():
        matching = blockers.setdefault(kind, [])
        covered = set(matching)
        if kind == "classification_change":
            covered.update(blockers.get("classification_mapping", []))
        matching.extend(sorted(active_task_ids - covered))
    return blockers
