from collections.abc import Sequence

from sqlalchemy import String, and_, case, cast, delete, func, literal, select, true, union_all
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.orm import aliased, load_only

from models.binary_change_results import BinaryChangeRepair, BinaryChangeResult
from models.change_results import ChangeResult, comparison_has_history
from models.classification_results import ClassificationResult
from models.inference_jobs import InferenceJob
from models.system_models import ModelBuildAttempt, SystemModel, SystemModelVersion
from models.users import User
from schemas.model.contracts import BusinessCapability, MLModelUpdateRequest


async def lock_system_model(db: AsyncSession, model_id: int) -> SystemModel | None:
    return await db.scalar(select(SystemModel).where(SystemModel.id == model_id).with_for_update())


async def get_system_model(db: AsyncSession, model_id: int) -> SystemModel | None:
    return await db.get(SystemModel, model_id)


async def get_version(db: AsyncSession, version_id: int) -> SystemModelVersion | None:
    return await db.get(SystemModelVersion, version_id)


async def get_models_and_versions(
    db: AsyncSession, references: set[tuple[int, int]],
) -> tuple[dict[int, SystemModel], dict[int, SystemModelVersion]]:
    """Load catalog entries for the supplied (model_id, version_id) pairs."""
    if not references:
        return {}, {}
    model_ids = {model_id for model_id, _ in references}
    version_ids = {version_id for _, version_id in references}
    versions = await db.scalars(select(SystemModelVersion).where(SystemModelVersion.id.in_(version_ids)))
    models = await db.scalars(select(SystemModel).where(SystemModel.id.in_(model_ids)))
    return {model.id: model for model in models}, {version.id: version for version in versions}


async def update_model_metadata(db: AsyncSession, model_id: int, metadata: MLModelUpdateRequest) -> bool:
    model = await get_system_model(db, model_id)
    if model is None:
        return False
    model.model_name = metadata.model_name
    model.description = metadata.description
    model.tags = metadata.tags
    return True


async def create_system_model(db: AsyncSession, model: SystemModel) -> None:
    db.add(model)
    await db.flush()


async def create_system_model_version(db: AsyncSession, version: SystemModelVersion) -> None:
    db.add(version)
    await db.flush()


async def has_model_version(db: AsyncSession, model_id: int, version: str) -> bool:
    version_id = await db.scalar(select(SystemModelVersion.id).where(
        SystemModelVersion.model_id == model_id, SystemModelVersion.version == version,
    ))
    return version_id is not None


async def list_model_versions(
    db: AsyncSession, model_id: int, *, lock: bool = False,
) -> Sequence[SystemModelVersion]:
    query = select(SystemModelVersion).where(SystemModelVersion.model_id == model_id)
    if lock:
        query = query.order_by(SystemModelVersion.id).with_for_update()
    else:
        query = query.order_by(SystemModelVersion.id.desc())
    return (await db.scalars(query)).all()


async def get_model_version(
    db: AsyncSession, model_id: int, version_id: int, *, lock: bool = False,
) -> SystemModelVersion | None:
    query = select(SystemModelVersion).where(
        SystemModelVersion.id == version_id, SystemModelVersion.model_id == model_id,
    )
    if lock:
        query = query.with_for_update()
    return await db.scalar(query)


async def get_visible_versions(
    db: AsyncSession, model_id: int, *, can_manage: bool, version_id: int | None = None,
) -> tuple[SystemModel | None, list[tuple[SystemModelVersion, ModelBuildAttempt | None]], bool]:
    join_condition = SystemModelVersion.model_id == SystemModel.id
    if not can_manage:
        join_condition &= SystemModelVersion.id == SystemModel.production_version_id
    if version_id is not None:
        join_condition &= SystemModelVersion.id == version_id
    query = select(SystemModel, SystemModelVersion).outerjoin(
        SystemModelVersion, join_condition,
    ).where(SystemModel.id == model_id).order_by(SystemModelVersion.id.desc())
    if not can_manage:
        public_rows = (await db.execute(query)).all()
        return (
            public_rows[0][0] if public_rows else None,
            [(version, None) for _, version in public_rows if version is not None],
            False,
        )

    # The version status and its progress must describe the same committed state.
    # A newly queued revalidation must not pick up the previous finished attempt.
    latest = select(ModelBuildAttempt).where(
        ModelBuildAttempt.version_id == SystemModelVersion.id, SystemModelVersion.status != "UPLOADING",
    ).order_by(ModelBuildAttempt.id.desc()).limit(1).correlate(SystemModelVersion).lateral()
    attempt = aliased(ModelBuildAttempt, latest)
    cleanup_pending = select(ModelBuildAttempt.id).where(
        ModelBuildAttempt.stage == "FAILED", ModelBuildAttempt.finished_at.is_(None),
    ).exists()
    rows = (await db.execute(query.add_columns(attempt, cleanup_pending).outerjoin(latest, true()).options(
        load_only(attempt.id, attempt.failure, attempt.progress, attempt.started_at, attempt.finished_at),
    ))).all()
    if not rows:
        return None, [], False
    versions = [(version, latest_attempt) for _, version, latest_attempt, _ in rows if version is not None]
    return rows[0][0], versions, rows[0][3]


async def lock_version_for_publication(
    db: AsyncSession, version_id: int,
) -> tuple[SystemModel, SystemModelVersion] | None:
    # Lock the model first, in the same order as uploads and version switches.
    model_id = await db.scalar(select(SystemModelVersion.model_id).where(SystemModelVersion.id == version_id))
    if model_id is None:
        return None
    model = (await db.execute(select(SystemModel).where(SystemModel.id == model_id).with_for_update())).scalar_one()
    version = (await db.execute(select(SystemModelVersion).where(SystemModelVersion.id == version_id).with_for_update())).scalar_one()
    return model, version


async def delete_catalog_entry(db: AsyncSession, model: SystemModel, version_ids: list[int]) -> None:
    model.production_version_id = None
    await db.flush()
    await db.execute(delete(ModelBuildAttempt).where(ModelBuildAttempt.version_id.in_(version_ids)))
    await db.execute(delete(SystemModelVersion).where(SystemModelVersion.model_id == model.id))
    await db.delete(model)


async def get_model_and_version(
    db: AsyncSession, model_id: int, *, version_id: int | None = None, lock_for_admission: bool = False,
) -> tuple[SystemModel | None, SystemModelVersion | None]:
    if not lock_for_admission:
        version_reference = SystemModel.production_version_id if version_id is None else version_id
        query = select(SystemModel, SystemModelVersion).outerjoin(
            SystemModelVersion, SystemModelVersion.id == version_reference,
        ).where(SystemModel.id == model_id)
        row = (await db.execute(query)).one_or_none()
        return (row[0], row[1]) if row is not None else (None, None)

    # Admissions can share the model row. Catalog writes take its exclusive
    # lock before changing a production pointer or an available version.
    locked_model_query = select(SystemModel).where(SystemModel.id == model_id).with_for_update(read=True)
    model = await db.scalar(locked_model_query.execution_options(populate_existing=True))
    if model is None:
        return None, None
    selected_version = model.production_version_id if version_id is None else version_id
    # Read version after acquiring the lock so a writer that just finished is visible.
    version = (await db.get(SystemModelVersion, selected_version, populate_existing=True)
               if selected_version is not None else None)
    return model, version


async def list_model_version_references(db: AsyncSession, version_ids: list[int], viewer_id: int):
    active_job = InferenceJob.status.in_(("QUEUED", "RUNNING", "STOPPING"))
    successful_job = InferenceJob.status == "SUCCEEDED"
    identification_type = case(
        (successful_job & (ClassificationResult.status == "SUCCEEDED"), "identification_history"),
        (active_job, "identification_task"),
        (successful_job & InferenceJob.finished_at.is_not(None), "identification_retry"),
        else_="identification_cleanup_pending",
    )
    binary_type = case(
        (successful_job & InferenceJob.binary_repair_id.is_(None), "binary_change_history"),
        (active_job, "binary_change_task"),
        else_="binary_change_cleanup_pending",
    )
    jobs = select(
        InferenceJob.version_id.label("version_id"),
        func.coalesce(ClassificationResult.user_id, BinaryChangeResult.user_id, BinaryChangeRepair.user_id).label("user_id"),
        case((InferenceJob.result_id.is_not(None), identification_type), else_=binary_type).label("record_type"),
        case((active_job, InferenceJob.status)).label("status"),
    ).select_from(InferenceJob).outerjoin(
        ClassificationResult,
        (ClassificationResult.id == InferenceJob.result_id)
        | (successful_job & (ClassificationResult.status == "SUCCEEDED")
           & (ClassificationResult.inference_job_id == InferenceJob.id)),
    ).outerjoin(BinaryChangeResult, BinaryChangeResult.id == InferenceJob.binary_result_id).outerjoin(
        BinaryChangeRepair, BinaryChangeRepair.id == InferenceJob.binary_repair_id,
    ).where(
        InferenceJob.version_id.in_(version_ids),
    )
    # Published jobs still awaiting cleanup also block deletion. Count that reason
    # at the job's primary target so shared identification histories cannot multiply it.
    published_job_cleanup = select(
        InferenceJob.version_id,
        func.coalesce(ClassificationResult.user_id, BinaryChangeResult.user_id),
        case((InferenceJob.result_id.is_not(None), "identification_cleanup_pending"),
             else_="binary_change_cleanup_pending"),
        cast(literal(None), String),
    ).select_from(InferenceJob).outerjoin(
        ClassificationResult, ClassificationResult.id == InferenceJob.result_id,
    ).outerjoin(BinaryChangeResult, BinaryChangeResult.id == InferenceJob.binary_result_id).where(
        InferenceJob.version_id.in_(version_ids), successful_job, InferenceJob.finished_at.is_(None),
        (ClassificationResult.status == "SUCCEEDED") | InferenceJob.binary_result_id.is_not(None),
    )
    # A later execution can release its version while history still points to the saved version.
    binary_version = BinaryChangeResult.model["version_id"].as_string()
    binary_histories = select(
        SystemModelVersion.id, BinaryChangeResult.user_id, literal("binary_change_history"), cast(literal(None), String),
    ).select_from(BinaryChangeResult).join(SystemModelVersion, cast(SystemModelVersion.id, String) == binary_version).join(
        InferenceJob, InferenceJob.binary_result_id == BinaryChangeResult.id,
    ).where(BinaryChangeResult.succeeded_at.is_not(None), ~successful_job, SystemModelVersion.id.in_(version_ids))
    # A comparison can remain active after its failed inference jobs release their FKs.
    # Its submitted version still needs protection until the orchestration ends.
    comparison_version = ChangeResult.submitted_inputs["model"]["version_id"].as_string()
    active_comparison = ChangeResult.status.in_(("PROCESSING", "STOPPING"))
    comparisons = select(
        SystemModelVersion.id, ChangeResult.user_id,
        case((comparison_has_history(), "classification_comparison_history"),
             else_="classification_comparison_task"),
        case((active_comparison & ~comparison_has_history(), ChangeResult.status)),
    ).select_from(ChangeResult).join(SystemModelVersion, cast(SystemModelVersion.id, String) == comparison_version).where(
        active_comparison | comparison_has_history(), SystemModelVersion.id.in_(version_ids),
    )
    records = union_all(jobs, published_job_cleanup, comparisons, binary_histories).subquery()
    scope = case(
        (User.id == viewer_id, "self"),
        (User.is_admin, "other_admins"),
        else_="ordinary_users",
    ).label("scope")
    columns = (records.c.version_id, scope, records.c.record_type, records.c.status)
    result = await db.execute(select(*columns, func.count()).select_from(records).join(
        User, User.id == records.c.user_id,
    ).group_by(*columns).order_by(
        records.c.version_id, (scope == "self").desc(), scope, records.c.record_type, records.c.status,
    ))
    return result.all()


def current_version_metadata_ready():
    return and_(
        SystemModel.production_version_id == SystemModelVersion.id,
        SystemModelVersion.status == "AVAILABLE",
        SystemModelVersion.image_digest.is_not(None),
        SystemModelVersion.package_sha256.is_not(None),
        SystemModelVersion.storage_key.is_not(None),
        SystemModel.model_type == SystemModelVersion.manifest["model_type"].as_string(),
    )


async def list_system_models(
    db: AsyncSession, *, page: int, page_size: int,
    keyword: str, model_type: str | None, business: BusinessCapability | None = None,
    include_latest: bool = False,
) -> tuple[list[tuple[SystemModel, SystemModelVersion | None, BusinessCapability | None]], int]:
    # Only admins can inspect the latest build when there is no current version.
    version_join = SystemModelVersion.id == SystemModel.production_version_id
    if include_latest and business is None:
        latest_version = (
            select(func.max(SystemModelVersion.id))
            .where(SystemModelVersion.model_id == SystemModel.id)
            .correlate(SystemModel).scalar_subquery()
        )
        version_join = SystemModelVersion.id == func.coalesce(SystemModel.production_version_id, latest_version)
    production_ready = current_version_metadata_ready()
    capability = case(
        (production_ready & (SystemModel.model_type == "land-cover"), "land-cover"),
        (production_ready & (SystemModel.model_type == "change-detection"), "binary-change"),
    )
    query = select(SystemModel, SystemModelVersion, capability).outerjoin(SystemModelVersion, version_join)
    if keyword:
        query = query.where(SystemModel.model_name.contains(keyword, autoescape=True))
    if model_type is not None:
        query = query.where(SystemModel.model_type == model_type)
    query = query.order_by(SystemModel.id.desc())
    if business is not None:
        # Asset checks run outside SQL. Return all metadata candidates so the
        # business catalog can filter before it counts and paginates.
        rows = (await db.execute(query.where(capability == business))).all()
        total = len(rows)
    else:
        total = (await db.execute(select(func.count()).select_from(query.order_by(None).subquery()))).scalar_one()
        rows = (await db.execute(query.offset((page - 1) * page_size).limit(page_size))).all()
    return [(model, version, business_capability) for model, version, business_capability in rows], total
