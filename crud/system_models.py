from sqlalchemy import and_, case, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from models.system_models import SystemModel, SystemModelVersion
from schemas.ml_models import BusinessCapability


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
