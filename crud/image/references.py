from dataclasses import dataclass

from sqlalchemy import String, case, cast, func, literal, or_, select, true, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from crud.change.results import comparison_has_reference_owner
from models.binary_change_results import BinaryChangeResult
from models.change_results import ChangeResult, comparison_has_history, comparison_has_saved_matrix
from models.classification_results import ClassificationResult
from models.inference_jobs import InferenceJob
from models.personal_tasks import PersonalTask, PersonalTaskAttempt, TaskKind


@dataclass(frozen=True)
class ImageReference:
    kind: TaskKind
    business_id: str
    user_id: int
    task_id: int | None
    status: str
    history_available: bool


async def list_image_references(db: AsyncSession, image_id: int) -> list[ImageReference]:
    """Find current owners of a source image without counting retry or merge receipts."""
    identification, comparison, binary = ClassificationResult, ChangeResult, BinaryChangeResult
    comparison_inputs = or_(comparison.before_image_id == image_id, comparison.after_image_id == image_id)
    comparison_status = case(((comparison.status == "FAILED") & comparison_has_saved_matrix(), "PARTIAL"),
                             else_=comparison.status)
    candidates = union_all(
        select(
            literal("identification").label("kind"), identification.id.label("business_id"),
            identification.user_id.label("user_id"), identification.status.label("status"),
            (identification.status == "SUCCEEDED").label("history_available"),
        ).where(identification.source_image_id == image_id),
        select(literal("classification_change"), cast(comparison.id, String), comparison.user_id, comparison_status,
               comparison_has_history())
        .where(comparison_inputs, comparison.phase != "MERGED"),
        select(literal("binary_change"), binary.id, binary.user_id, func.coalesce(InferenceJob.status, "UNVERIFIED"),
               binary.succeeded_at.is_not(None))
        .outerjoin(InferenceJob, InferenceJob.binary_result_id == binary.id)
        .where(or_(binary.inputs[0]["id"].as_string() == str(image_id),
                   binary.inputs[1]["id"].as_string() == str(image_id))),
    ).subquery()
    task, attempt = PersonalTask, PersonalTaskAttempt
    owner = (
        select(task.id.label("task_id"), attempt.attempt_no, attempt.status)
        .join(attempt, attempt.task_id == task.id)
        .where(task.kind == candidates.c.kind, task.user_id == candidates.c.user_id,
               attempt.business_id == candidates.c.business_id)
        .lateral()
    )
    # A comparison's internal computation is part of its reference on the same image.
    # A published classification remains independently visible in history.
    covered_by_comparison = select(comparison.id).where(
        comparison.user_id == candidates.c.user_id, comparison_has_reference_owner(), comparison_inputs,
        or_(comparison.before_result_id == candidates.c.business_id, comparison.after_result_id == candidates.c.business_id,
            comparison.submitted_inputs["before"]["result_id"].as_string() == candidates.c.business_id,
            comparison.submitted_inputs["after"]["result_id"].as_string() == candidates.c.business_id),
    ).exists()
    # A removed task's primary result may still be the worker's source for another image.
    unfinished_identification = select(InferenceJob.id).where(
        InferenceJob.result_id == candidates.c.business_id, InferenceJob.finished_at.is_(None),
    ).exists()
    rows = await db.execute(
        select(candidates.c.kind, candidates.c.business_id, candidates.c.user_id, owner.c.task_id,
               case((owner.c.status.in_(("CANCELLED", "STOPPING", "STOPPED")), owner.c.status), else_=candidates.c.status),
               candidates.c.history_available)
        .select_from(candidates.outerjoin(owner, true()))
        .where(or_(candidates.c.kind != "identification", candidates.c.status == "SUCCEEDED",
                   owner.c.task_id.is_not(None),
                   ~covered_by_comparison & (candidates.c.status.in_(("PROCESSING", "STOPPING")) | unfinished_identification)))
        .order_by(candidates.c.kind, owner.c.task_id, owner.c.attempt_no.desc(), candidates.c.business_id)
    )
    references: dict[tuple[TaskKind, int | str], ImageReference] = {}
    for kind, business_id, user_id, task_id, status, history_available in rows:
        references.setdefault((kind, task_id if task_id is not None else business_id),
                              ImageReference(kind, business_id, user_id, task_id, status, history_available))
    return list(references.values())
