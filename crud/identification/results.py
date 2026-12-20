from datetime import datetime, timezone

from sqlalchemy import exists, func, or_, select, update
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from crud.history.succeeded import get_for_user, list_for_user
from models.classification_results import ClassificationResult
from models.inference_jobs import InferenceJob
from models.system_models import SystemModel, SystemModelVersion
from schemas.identification.status import FAILED, PROCESSING, SUCCEEDED
from utils.gis.classification_area import validate_class_area_m2


async def get_result_by_id(
    db: AsyncSession,
    result_id: str,
    user_id: int,
) -> ClassificationResult | None:
    result = await db.execute(
        select(ClassificationResult).where(
            ClassificationResult.id == result_id,
            ClassificationResult.user_id == user_id,
        )
    )
    return result.scalar_one_or_none()


async def get_result_by_identity(
    db: AsyncSession,
    user_id: int,
    identity_sha256: str,
) -> ClassificationResult | None:
    result = await db.execute(
        select(ClassificationResult).filter_by(
            user_id=user_id,
            identity_sha256=identity_sha256,
        )
    )
    return result.scalar_one_or_none()


async def list_succeeded_history(
    db: AsyncSession,
    user_id: int,
    *,
    offset: int,
    limit: int,
) -> tuple[list[ClassificationResult], int]:
    return await list_for_user(
        db,
        ClassificationResult,
        user_id,
        offset=offset,
        limit=limit,
    )


async def get_succeeded_history_by_id(
    db: AsyncSession,
    result_id: str,
    user_id: int,
) -> ClassificationResult | None:
    return await get_for_user(db, ClassificationResult, result_id, user_id)


async def get_latest_by_sources(
    db: AsyncSession,
    user_id: int,
    source_image_id: int,
    source_model_id: int,
) -> ClassificationResult | None:
    result = await db.execute(
        select(ClassificationResult)
        .where(
            ClassificationResult.user_id == user_id,
            ClassificationResult.source_image_id == source_image_id,
            ClassificationResult.source_model_id == source_model_id,
        )
        .order_by(ClassificationResult.created_at.desc())
        .limit(1)
    )
    return result.scalar_one_or_none()


async def get_registry_source(
    db: AsyncSession, version_id: int, model_id: int,
) -> tuple[SystemModelVersion | None, SystemModel | None]:
    version = await db.get(SystemModelVersion, version_id)
    model = await db.get(SystemModel, model_id)
    return version, model


async def lock_classification_staging(db: AsyncSession, user_id: int) -> None:
    # Keep staging in period order from overlapping history's sorted batch deletion.
    await db.execute(select(func.pg_advisory_xact_lock(
        func.hashtextextended(f"classification-staging:{user_id}", 0),
    )))


async def stage_queued_result(
    db: AsyncSession,
    *,
    result_id: str,
    user_id: int,
    image_id: int,
    source_snapshot: dict,
    identity_sha256: str,
    image_content_sha256: str,
    weight_content_sha256: str,
    inference_parameters: dict,
    classification_scheme_version: str,
    pipeline_version: str,
    grid_policy_version: str,
    now: datetime,
) -> ClassificationResult | None:
    await db.execute(insert(ClassificationResult).values(
        id=result_id, user_id=user_id, source_image_id=image_id, source_model_id=None,
        source_snapshot=source_snapshot, identity_sha256=identity_sha256, image_content_sha256=image_content_sha256,
        weight_content_sha256=weight_content_sha256, inference_parameters=inference_parameters,
        classification_scheme_version=classification_scheme_version, pipeline_version=pipeline_version,
        grid_policy_version=grid_policy_version, status=PROCESSING, started_at=now, heartbeat_at=now,
        lease_owner="inference-queue", lease_expires_at=None,
    ).on_conflict_do_nothing(index_elements=["user_id", "identity_sha256"]))
    return await db.scalar(select(ClassificationResult).where(
        ClassificationResult.user_id == user_id, ClassificationResult.identity_sha256 == identity_sha256,
    ).with_for_update())


def reset_queued_result(row: ClassificationResult) -> None:
    row.status, row.failure_detail, row.completed_at = PROCESSING, None, None
    row.area_status, row.class_area_m2, row.area_completed_at, row.area_failure_detail = "NOT_COMPUTED", None, None, None


async def get_inference_result(
    db: AsyncSession, result_id: str, *, refresh: bool = False,
) -> ClassificationResult | None:
    return await db.get(ClassificationResult, result_id, populate_existing=refresh)


def complete_inference_result(row: ClassificationResult, finished_at: datetime) -> None:
    row.status, row.completed_at, row.failure_detail = SUCCEEDED, finished_at, None


def save_inference_output(row: ClassificationResult, stored, metadata, report, areas, area_failure_detail) -> None:
    row.class_area_m2, row.area_failure_detail = areas, area_failure_detail
    row.area_status = "SUCCEEDED" if area_failure_detail is None else "FAILED"
    row.area_completed_at = datetime.now(timezone.utc)
    row.classes_path, row.valid_mask_path = str(stored.classes_path), str(stored.valid_mask_path)
    row.crs, row.transform = metadata.crs, list(metadata.transform)
    row.raster_width, row.raster_height = metadata.width, metadata.height
    row.resolution, row.bounds = list(metadata.resolution), list(metadata.bounds)
    row.generation_metrics = report


def fail_inference_result(row: ClassificationResult, detail: str) -> None:
    row.status, row.failure_detail, row.completed_at = FAILED, detail, datetime.now(timezone.utc)


async def invalidate_succeeded_result(
    db: AsyncSession,
    result_id: str,
    user_id: int,
) -> bool:
    result = await db.execute(
        update(ClassificationResult)
        .where(
            ClassificationResult.id == result_id,
            ClassificationResult.user_id == user_id,
            ClassificationResult.status == SUCCEEDED,
        )
        .values(
            status=FAILED,
            failure_detail="识别结果文件缺失或损坏",
            completed_at=datetime.now(timezone.utc),
            class_area_m2=None,
            area_status="NOT_COMPUTED",
            area_completed_at=None,
            area_failure_detail=None,
        )
    )
    return result.rowcount == 1


def _current_generation(result_id, user_id, lease_owner, completed_at):
    return update(ClassificationResult).where(
        ClassificationResult.id == result_id,
        ClassificationResult.user_id == user_id,
        ClassificationResult.status == SUCCEEDED,
        ClassificationResult.lease_owner == lease_owner,
        ClassificationResult.completed_at == completed_at,
    )


async def mark_area_succeeded(
    db: AsyncSession,
    *,
    result_id: str,
    user_id: int,
    lease_owner: str,
    completed_at: datetime,
    class_area_m2,
    area_completed_at: datetime,
) -> bool:
    areas = validate_class_area_m2(class_area_m2)
    result = await db.execute(
        _current_generation(result_id, user_id, lease_owner, completed_at).values(
            class_area_m2=areas,
            area_status=SUCCEEDED,
            area_completed_at=area_completed_at,
            area_failure_detail=None,
        )
    )
    return result.rowcount == 1


async def mark_area_failed(
    db: AsyncSession,
    *,
    result_id: str,
    user_id: int,
    lease_owner: str,
    completed_at: datetime,
    detail: str,
    area_completed_at: datetime,
) -> bool:
    result = await db.execute(
        _current_generation(result_id, user_id, lease_owner, completed_at).values(
            class_area_m2=None,
            area_status=FAILED,
            area_completed_at=area_completed_at,
            area_failure_detail=detail[:4000],
        )
    )
    return result.rowcount == 1


async def expire_processing_results_without_job(db: AsyncSession, *, now: datetime) -> int:
    statement = (
        update(ClassificationResult)
        .where(
            ClassificationResult.status == PROCESSING,
            ~exists().where(InferenceJob.result_id == ClassificationResult.id),
            or_(
                ClassificationResult.lease_expires_at.is_(None),
                ClassificationResult.lease_expires_at <= now,
            ),
        )
        .values(
            status=FAILED,
            completed_at=now,
            failure_detail="处理进程中断，可重新提交",
            lease_expires_at=None,
        )
    )
    result = await db.execute(statement)
    return result.rowcount


async def result_ids_for_owner(db: AsyncSession, user_id: int) -> tuple[str, ...]:
    return tuple(await db.scalars(select(ClassificationResult.id).where(ClassificationResult.user_id == user_id)))


async def has_unfinished_classification(db: AsyncSession, user_id: int) -> bool:
    return await db.scalar(select(ClassificationResult.id).where(
        ClassificationResult.user_id == user_id,
        or_(ClassificationResult.status == PROCESSING, exists().where(
            InferenceJob.result_id == ClassificationResult.id,
            InferenceJob.finished_at.is_(None),
        )),
    ).limit(1)) is not None


async def try_area_guard(db: AsyncSession, user_id: int, *, scanning: bool) -> bool:
    key = func.hashtextextended(f"classification-area:{user_id}", 0)
    lock = func.pg_try_advisory_xact_lock_shared if scanning else func.pg_try_advisory_xact_lock
    return bool(await db.scalar(select(lock(key))))
