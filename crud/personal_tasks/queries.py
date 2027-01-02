from dataclasses import dataclass
from datetime import datetime
from functools import cache
from uuid import UUID

from sqlalchemy import BigInteger, String, and_, bindparam, case, cast, func, or_, select, true
from sqlalchemy.dialects.postgresql import aggregate_order_by
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import InstrumentedAttribute, aliased, load_only, undefer
from sqlalchemy.sql import ColumnElement

from crud.inference.jobs import QUEUE_ORDER, classification_job_reference
from crud.inference.worker_status import WorkerAvailability, select_availability
from models.binary_change_results import BinaryChangeRepair, BinaryChangeRequest, BinaryChangeResult
from models.change_results import ChangeRequest, ChangeResult, comparison_has_saved_matrix
from models.change_zip_exports import ChangeZipExport
from models.classification_results import ClassificationResult
from models.exports import VectorExport
from models.images import Image
from models.identification_requests import IdentificationRequest
from models.inference_jobs import InferenceJob
from models.pdf_report_exports import PdfReportExport
from models.personal_tasks import PersonalTask, PersonalTaskAttempt
from models.system_models import SystemModel, SystemModelVersion
from schemas.change.status import ACTIVE_MAPPING_STATES
from schemas.personal_tasks.contracts import TaskKind, TaskStatus, TaskStatusFilter


STATUSES = {
    "active": ("QUEUED", "RUNNING", "STOPPING"),
    "complete": ("SUCCEEDED", "PARTIAL"),
    "failed": ("FAILED",),
}


@dataclass
class TaskSnapshot:
    task: PersonalTask
    attempt: PersonalTaskAttempt
    identification: ClassificationResult | None
    binary: BinaryChangeResult | None
    change: ChangeResult | None
    binding: ChangeRequest | None
    job: InferenceJob | None
    before: ClassificationResult | None
    before_job: InferenceJob | None
    after: ClassificationResult | None
    after_job: InferenceJob | None
    position: int | None
    before_position: int | None
    after_position: int | None
    image_path: str | None
    after_path: str | None
    image_name: str | None
    after_name: str | None
    model: SystemModel | None
    version: SystemModelVersion | None
    availability: WorkerAvailability
    status: TaskStatus
    observed_at: datetime
    attempts: list[dict] | None
    identification_request_id: UUID | None
    identification_selection: dict | None
    export: VectorExport | None
    repair: BinaryChangeRepair | None = None
    pdf_report: PdfReportExport | None = None
    change_zip: ChangeZipExport | None = None
    binary_receipt: BinaryChangeRequest | None = None


def _owned_classification_job(result, job):
    source = aliased(ClassificationResult)
    owner_matches = select(source.id).where(
        source.id == job.result_id, source.user_id == result.user_id, source.identity_sha256 == result.identity_sha256,
    ).exists()
    return and_(classification_job_reference(result, job), owner_matches)


def _stored_id(value):
    # Old snapshots are JSON without a numeric column constraint.
    return cast(case((value.op("~")(r"^[0-9]{1,10}$"), value)), BigInteger)


def _current_tasks(user_id: int | ColumnElement[int], task_id: int | ColumnElement[int] | None):
    task, attempt = PersonalTask, PersonalTaskAttempt
    identification, binary, change, job = ClassificationResult, BinaryChangeResult, ChangeResult, InferenceJob
    status = case(
        (attempt.status.in_(("CANCELLED", "STOPPING", "STOPPED")), attempt.status),
        (change.mapping_status.in_(ACTIVE_MAPPING_STATES), "RUNNING"),
        (and_(change.status == "FAILED", comparison_has_saved_matrix()), "PARTIAL"),
        (change.mapping_status == "SUCCEEDED", "SUCCEEDED"),
        (attempt.status.in_(("FAILED", "TIMEOUT")), "FAILED"),
        (attempt.status == "SUCCEEDED", "SUCCEEDED"),
        (or_(VectorExport.status == "queued", PdfReportExport.status == "queued", ChangeZipExport.status == "queued"), "QUEUED"),
        (or_(identification.status == "FAILED", change.status == "FAILED", job.status.in_(("FAILED", "TIMEOUT"))), "FAILED"),
        (or_(identification.status == "SUCCEEDED", change.status == "SUCCEEDED", and_(binary.id.is_not(None), job.status == "SUCCEEDED")), "SUCCEEDED"),
        (job.status == "QUEUED", "QUEUED"),
        else_="RUNNING",
    ).label("status")
    query = (
        select(
            task.id, task.kind, task.created_at, attempt.attempt_no, status,
            identification.id.label("identification_id"), binary.id.label("binary_id"),
            change.id.label("change_id"), job.id.label("job_id"), VectorExport.id.label("export_id"),
            BinaryChangeRepair.id.label("repair_id"),
            PdfReportExport.id.label("pdf_report_id"),
            ChangeZipExport.id.label("change_zip_id"),
        ).select_from(task).join(attempt, and_(attempt.task_id == task.id, attempt.attempt_no == task.current_attempt_no))
        .outerjoin(identification, and_(task.kind == "identification", attempt.business_id == identification.id,
                                       identification.user_id == task.user_id))
        .outerjoin(BinaryChangeRepair, and_(
            task.kind == "binary_repair", BinaryChangeRepair.personal_task_id == task.id,
            BinaryChangeRepair.user_id == task.user_id, BinaryChangeRepair.result_id == attempt.business_id,
        ))
        .outerjoin(binary, and_(task.kind.in_(("binary_change", "binary_repair")), attempt.business_id == binary.id,
                                binary.user_id == task.user_id))
        .outerjoin(change, and_(change.id == cast(case((task.kind == "classification_change", attempt.business_id)), BigInteger),
                               change.user_id == task.user_id))
        .outerjoin(job, or_(
            _owned_classification_job(identification, job),
            and_(task.kind == "binary_change", job.binary_result_id == binary.id),
            job.binary_repair_id == BinaryChangeRepair.id,
        ))
        .outerjoin(VectorExport, and_(task.kind == "vector_export", VectorExport.task_id == task.id,
                                      VectorExport.user_id == task.user_id))
        .outerjoin(PdfReportExport, and_(task.kind == "pdf_report", PdfReportExport.task_id == task.id,
                                         PdfReportExport.user_id == task.user_id))
        .outerjoin(ChangeZipExport, and_(task.kind == "change_zip", ChangeZipExport.task_id == task.id,
                                          ChangeZipExport.user_id == task.user_id))
        .where(
            task.user_id == user_id, or_(change.id.is_(None), change.phase != "MERGED"),
            or_(task.kind.not_in(("binary_change", "binary_repair")), binary.id.is_not(None)),
            or_(task.kind != "binary_repair", and_(BinaryChangeRepair.id.is_not(None), binary.succeeded_at.is_not(None))),
            or_(task.kind != "classification_change", change.id.is_not(None)),
            or_(task.kind != "vector_export", VectorExport.id.is_not(None)),
            or_(task.kind != "pdf_report", PdfReportExport.id.is_not(None)),
            or_(task.kind != "change_zip", ChangeZipExport.id.is_not(None)),
            or_(attempt.status != "SUCCEEDED", identification.id.is_not(None), binary.id.is_not(None),
                change.id.is_not(None), VectorExport.id.is_not(None), PdfReportExport.id.is_not(None),
                ChangeZipExport.id.is_not(None)),
        )
    )
    if task_id is not None:
        query = query.where(task.id == task_id)
    return query.cte("current_tasks")


def _attempt_history():
    attempt = PersonalTaskAttempt
    data = func.json_build_object(
        "number", attempt.attempt_no, "status", attempt.status, "started_at", attempt.started_at,
        "finished_at", attempt.finished_at, "failure", attempt.failure,
    )
    return select(func.json_agg(aggregate_order_by(data, attempt.attempt_no.desc()))).where(
        attempt.task_id == PersonalTask.id,
    ).correlate(PersonalTask).scalar_subquery()


def _snapshot_statement(
    user_id: int | ColumnElement[int], *, offset: int = 0, limit: int = 1, kind: TaskKind | None = None,
    status: TaskStatusFilter | None = None, task_id: int | ColumnElement[int] | None = None,
):
    current = _current_tasks(user_id, task_id)
    filters = []
    if kind is not None:
        filters.append(current.c.kind == kind)
    if status is not None:
        filters.append(current.c.status.in_(STATUSES[status]))
    stats = select(
        func.count().filter(*filters).label("total"),
        func.count().filter(current.c.status.in_(STATUSES["active"])).label("active_count"),
    ).select_from(current).cte("task_counts")
    page = select(current).where(*filters).order_by(
        current.c.created_at.desc(), current.c.id.desc(),
    ).offset(offset).limit(limit).cte("task_page")

    task, attempt = PersonalTask, PersonalTaskAttempt
    identification, binary, change, job = ClassificationResult, BinaryChangeResult, ChangeResult, InferenceJob
    before, after = aliased(identification), aliased(identification)
    before_job, after_job = aliased(job), aliased(job)
    last_image = aliased(Image)
    queue = select(job.id, func.row_number().over(order_by=QUEUE_ORDER).label("position")).where(
        job.status == "QUEUED",
    ).cte("queue_positions")
    before_queue, after_queue = queue.alias(), queue.alias()
    first_image_id: ColumnElement[int] = func.coalesce(
        identification.source_image_id, change.before_image_id, _stored_id(binary.inputs[0]["id"].as_string()),
    )
    last_image_id: ColumnElement[int] = func.coalesce(change.after_image_id, _stored_id(binary.inputs[1]["id"].as_string()))
    version_id = func.coalesce(
        _stored_id(identification.source_snapshot["model"]["version_id"].as_string()),
        _stored_id(binary.model["version_id"].as_string()), _stored_id(change.submitted_inputs["model"]["version_id"].as_string()),
    )
    model_id = func.coalesce(
        _stored_id(identification.source_snapshot["model"]["id"].as_string()),
        _stored_id(binary.model["id"].as_string()), _stored_id(change.submitted_inputs["model"]["id"].as_string()),
    )
    version_columns: tuple[InstrumentedAttribute, ...] = (
        SystemModelVersion.model_id, SystemModelVersion.status, SystemModelVersion.image_digest,
        SystemModelVersion.package_sha256, SystemModelVersion.storage_key, SystemModelVersion.manifest,
    )
    if task_id is not None:
        version_columns = (*version_columns, SystemModelVersion.version, SystemModelVersion.asset_index,
                           SystemModelVersion.manifest_sha256)
    query = (
        select(
            stats.c.total, stats.c.active_count, task, attempt, identification, binary, change, ChangeRequest, job,
            before, before_job, after, after_job, queue.c.position, before_queue.c.position, after_queue.c.position,
            Image.img_path, last_image.img_path, Image.image_name, last_image.image_name,
            SystemModel, SystemModelVersion, select_availability(), page.c.status,
            func.statement_timestamp(), _attempt_history() if task_id is not None else cast(None, String),
            IdentificationRequest.request_id, IdentificationRequest.selection, VectorExport, BinaryChangeRepair, PdfReportExport,
            ChangeZipExport,
        ).select_from(stats.outerjoin(page, true()))
        .outerjoin(task, task.id == page.c.id)
        .outerjoin(attempt, and_(attempt.task_id == page.c.id, attempt.attempt_no == page.c.attempt_no))
        .outerjoin(IdentificationRequest, and_(
            task.kind == "identification", IdentificationRequest.user_id == task.user_id,
            IdentificationRequest.task_id == task.id, IdentificationRequest.attempt_no == attempt.attempt_no,
            IdentificationRequest.is_primary.is_(True),
        ))
        .outerjoin(identification, identification.id == page.c.identification_id)
        .outerjoin(binary, binary.id == page.c.binary_id)
        .outerjoin(change, change.id == page.c.change_id)
        .outerjoin(VectorExport, VectorExport.id == page.c.export_id)
        .outerjoin(PdfReportExport, PdfReportExport.id == page.c.pdf_report_id)
        .outerjoin(ChangeZipExport, ChangeZipExport.id == page.c.change_zip_id)
        .outerjoin(BinaryChangeRepair, BinaryChangeRepair.id == page.c.repair_id)
        .outerjoin(ChangeRequest, and_(ChangeRequest.user_id == task.user_id, ChangeRequest.request_id == change.request_id,
                                       ChangeRequest.change_result_id == change.id))
        .outerjoin(job, job.id == page.c.job_id)
        .outerjoin(before, and_(before.user_id == task.user_id,
                                before.id == change.submitted_inputs["before"]["result_id"].as_string(),
                                before.identity_sha256 == change.submitted_inputs["before"]["identity_sha256"].as_string()))
        .outerjoin(after, and_(after.user_id == task.user_id,
                               after.id == change.submitted_inputs["after"]["result_id"].as_string(),
                               after.identity_sha256 == change.submitted_inputs["after"]["identity_sha256"].as_string()))
        .outerjoin(before_job, and_(change.status == "PROCESSING", _owned_classification_job(before, before_job)))
        .outerjoin(after_job, and_(change.status == "PROCESSING", _owned_classification_job(after, after_job)))
        .outerjoin(queue, queue.c.id == job.id)
        .outerjoin(before_queue, before_queue.c.id == before_job.id)
        .outerjoin(after_queue, after_queue.c.id == after_job.id)
        .outerjoin(Image, and_(Image.id == first_image_id, Image.user_id == task.user_id))
        .outerjoin(last_image, and_(last_image.id == last_image_id, last_image.user_id == task.user_id))
        .outerjoin(SystemModelVersion, and_(SystemModelVersion.id == version_id, SystemModelVersion.model_id == model_id))
        .outerjoin(SystemModel, SystemModel.id == SystemModelVersion.model_id)
        .options(
            load_only(identification.status, identification.source_image_id,
                      identification.source_snapshot, identification.image_content_sha256, identification.inference_parameters,
                      identification.failure_detail, identification.heartbeat_at,
                      identification.completed_at),
            load_only(binary.user_id, binary.inputs, binary.model, binary.succeeded_at),
            load_only(change.request_id, change.status, change.before_image_id, change.after_image_id,
                      change.submitted_inputs, change.before_result_id, change.after_result_id,
                      change.before_identity_sha256, change.after_identity_sha256, change.phase, change.heartbeat_at,
                      change.completed_at, change.error_code, change.error_http_status, change.error_message,
                      change.error_data, change.lease_owner, change.user_id, change.mapping_status,
                      change.mapping_attempt_id, change.mapping_message, change.mapping_stop_requested_at,
                      change.analysis_identity_sha256, change.artifact_metadata),
            load_only(ChangeRequest.before_source, ChangeRequest.after_source, ChangeRequest.selection),
            load_only(job.status, job.execution_stage, job.last_execution_stage, job.failure,
                      job.progress_updated_at, job.started_at, job.finished_at),
            load_only(before.status, before.heartbeat_at, before.image_content_sha256),
            load_only(after.status, after.heartbeat_at, after.image_content_sha256),
            load_only(before_job.status, before_job.execution_stage, before_job.last_execution_stage,
                      before_job.failure, before_job.progress_updated_at, before_job.started_at),
            load_only(after_job.status, after_job.execution_stage, after_job.last_execution_stage,
                      after_job.failure, after_job.progress_updated_at, after_job.started_at),
            load_only(SystemModel.model_type, SystemModel.model_name, SystemModel.production_version_id),
            load_only(*version_columns),
        ).order_by(page.c.created_at.desc(), page.c.id.desc())
    )
    if task_id is not None:
        query = (
            query.add_columns(BinaryChangeRequest)
            .outerjoin(BinaryChangeRequest, and_(
                task.kind == "binary_change", BinaryChangeRequest.user_id == task.user_id,
                BinaryChangeRequest.personal_task_id == task.id, BinaryChangeRequest.attempt_no == attempt.attempt_no,
                BinaryChangeRequest.is_primary.is_(True),
            ))
            .options(load_only(BinaryChangeRequest.selection), undefer(PdfReportExport.snapshot))
        )
    return query


@cache
def _detail_statement():
    return _snapshot_statement(
        bindparam("detail_user_id", type_=PersonalTask.user_id.type),
        task_id=bindparam("detail_task_id", type_=PersonalTask.id.type),
    )


async def snapshots(
    db: AsyncSession, user_id: int, *, offset: int = 0, limit: int = 1, kind: TaskKind | None = None,
    status: TaskStatusFilter | None = None, task_id: int | None = None,
) -> tuple[list[TaskSnapshot], int, int]:
    if task_id is not None and (offset, limit, kind, status) == (0, 1, None, None):
        result = await db.execute(_detail_statement(), {"detail_user_id": user_id, "detail_task_id": task_id})
    else:
        result = await db.execute(_snapshot_statement(user_id, offset=offset, limit=limit, kind=kind, status=status, task_id=task_id))
    rows = result.all()
    total, active_count = rows[0][:2]
    return [TaskSnapshot(*row[2:]) for row in rows if row[2] is not None], total, active_count


async def owned_task_attempt_number(db: AsyncSession, user_id: int, task_id: int, kind: str) -> int | None:
    current = _current_tasks(user_id, task_id)
    return await db.scalar(select(current.c.attempt_no).where(current.c.kind == kind))
