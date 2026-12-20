from sqlalchemy import String, and_, case, cast, func, select, union_all
from sqlalchemy.ext.asyncio import AsyncSession

from models.binary_change_results import BinaryChangeResult
from models.change_results import ChangeResult
from models.classification_results import ClassificationResult
from models.inference_jobs import InferenceJob
from models.system_models import SystemModel, SystemModelVersion
from models.users import User
from schemas.ml_models import BusinessCapability


async def lock_model_and_get_version(
    db: AsyncSession, model_id: int, *, version_id: int | None = None,
) -> tuple[SystemModel | None, SystemModelVersion | None]:
    model = await db.scalar(select(SystemModel).where(SystemModel.id == model_id).with_for_update())
    if model is None:
        return None, None
    selected_version = model.production_version_id if version_id is None else version_id
    version = await db.get(SystemModelVersion, selected_version) if selected_version is not None else None
    return model, version


async def list_model_version_references(db: AsyncSession, version_ids: list[int], viewer_id: int):
    active_job = InferenceJob.status.in_(("QUEUED", "RUNNING"))
    successful_job = InferenceJob.status == "SUCCEEDED"
    identification_type = case(
        (successful_job & (ClassificationResult.status == "SUCCEEDED"), "identification_history"),
        (active_job, "identification_task"),
        (successful_job & InferenceJob.finished_at.is_not(None), "identification_retry"),
        else_="identification_cleanup_pending",
    )
    binary_type = case(
        (successful_job, "binary_change_history"),
        (active_job, "binary_change_task"),
        else_="binary_change_cleanup_pending",
    )
    jobs = select(
        InferenceJob.version_id.label("version_id"),
        func.coalesce(ClassificationResult.user_id, BinaryChangeResult.user_id).label("user_id"),
        case((InferenceJob.result_id.is_not(None), identification_type), else_=binary_type).label("record_type"),
        case((active_job, InferenceJob.status)).label("status"),
    ).select_from(InferenceJob).outerjoin(
        ClassificationResult, ClassificationResult.id == InferenceJob.result_id,
    ).outerjoin(BinaryChangeResult, BinaryChangeResult.id == InferenceJob.binary_result_id).where(
        InferenceJob.version_id.in_(version_ids),
    )
    # A comparison can remain active after its failed inference jobs release their FKs.
    # Its submitted version still needs protection until the orchestration ends.
    comparison_version = ChangeResult.submitted_inputs["model"]["version_id"].as_string()
    comparisons = select(
        SystemModelVersion.id, ChangeResult.user_id,
        case((ChangeResult.status == "SUCCEEDED", "classification_comparison_history"),
             else_="classification_comparison_task"),
        case((ChangeResult.status == "PROCESSING", ChangeResult.status)),
    ).select_from(ChangeResult).join(SystemModelVersion, cast(SystemModelVersion.id, String) == comparison_version).where(
        ChangeResult.status.in_(("PROCESSING", "SUCCEEDED")), SystemModelVersion.id.in_(version_ids),
    )
    records = union_all(jobs, comparisons).subquery()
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


async def list_system_models(
    db: AsyncSession, *, page: int, page_size: int,
    keyword: str, model_type: str | None, business: BusinessCapability | None = None,
) -> tuple[list[tuple[SystemModel, SystemModelVersion | None, BusinessCapability | None]], int]:
    # Without a production version, expose the latest version's public status
    # so uploading/building/failed models remain visible in the catalog.
    latest_version = (
        select(func.max(SystemModelVersion.id))
        .where(SystemModelVersion.model_id == SystemModel.id)
        .correlate(SystemModel).scalar_subquery()
    )
    production_ready = and_(
        SystemModel.production_version_id == SystemModelVersion.id,
        SystemModelVersion.status == "AVAILABLE",
        SystemModelVersion.image_digest.is_not(None),
        SystemModelVersion.package_sha256.is_not(None),
    )
    capability = case(
        (production_ready & (SystemModel.model_type == "land-cover"), "land-cover"),
        (production_ready & (SystemModel.model_type == "change-detection")
         & SystemModelVersion.storage_key.is_not(None)
         & (SystemModelVersion.manifest["model_type"].as_string() == "change-detection"), "binary-change"),
    )
    query = select(SystemModel, SystemModelVersion, capability).outerjoin(
        SystemModelVersion,
        SystemModelVersion.id == func.coalesce(SystemModel.production_version_id, latest_version),
    )
    if keyword:
        query = query.where(SystemModel.model_name.contains(keyword, autoescape=True))
    if model_type is not None:
        query = query.where(SystemModel.model_type == model_type)
    if business is not None:
        query = query.where(capability == business)
    total = (await db.execute(select(func.count()).select_from(query.subquery()))).scalar_one()
    rows = await db.execute(query.order_by(SystemModel.id.desc()).offset((page - 1) * page_size).limit(page_size))
    return [(model, version, business_capability) for model, version, business_capability in rows], total
