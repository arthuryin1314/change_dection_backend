from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import exists, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.dialects.postgresql import insert

from models.change_results import ChangeRequest, ChangeResult
from models.classification_results import ClassificationResult
from models.system_models import SystemModel, SystemModelVersion
from crud.history.succeeded import get_for_user, list_for_user
from schemas.change.errors import CHANGE_RESULT_INTERRUPTED
from schemas.change.status import FAILED, PROCESSING, SUCCEEDED
from schemas.change.versions import CALCULATION_VERSION, GRID_POLICY_VERSION
from schemas.identification.status import (
    PROCESSING as CLASSIFICATION_PROCESSING,
    SUCCEEDED as CLASSIFICATION_SUCCEEDED,
)


STALE_AFTER = timedelta(seconds=120)


class ClassificationSourceUnavailable(RuntimeError):
    def __init__(self):
        super().__init__("识别结果已不可用，请重新提交变化分析")


async def lock_classification_sources(db: AsyncSession, user_id: int, result_ids, *, staged=False) -> None:
    ids = {result_id for result_id in result_ids if result_id is not None}
    if not ids:
        return
    statuses = (CLASSIFICATION_PROCESSING, CLASSIFICATION_SUCCEEDED) if staged else (CLASSIFICATION_SUCCEEDED,)
    current = await db.scalars(select(ClassificationResult.id).where(
        ClassificationResult.id.in_(ids), ClassificationResult.user_id == user_id,
        ClassificationResult.status.in_(statuses),
    ).order_by(ClassificationResult.id).with_for_update(read=True, key_share=True))
    if set(current) != ids:
        raise ClassificationSourceUnavailable()


def history_model_available_clause():
    model = ChangeResult.submitted_inputs["model"]
    registered = select(SystemModelVersion.id).join(
        SystemModel, SystemModel.production_version_id == SystemModelVersion.id,
    ).where(
        SystemModel.id == model["id"].as_integer(),
        SystemModelVersion.id == model["version_id"].as_integer(),
        SystemModelVersion.model_id == SystemModel.id,
        SystemModelVersion.status == "AVAILABLE",
        SystemModelVersion.image_digest.is_not(None),
    )
    return ChangeResult.source_model_id.is_not(None) | registered.exists()


async def get_history_model_availability(db: AsyncSession, rows: Sequence[ChangeResult]) -> dict[int, bool]:
    available = {row.id: row.source_model_id is not None for row in rows}
    registered_ids = [row.id for row in rows if "version_id" in row.submitted_inputs.get("model", {})]
    if registered_ids:
        registered = await db.execute(
            select(ChangeResult.id, history_model_available_clause()).where(ChangeResult.id.in_(registered_ids))
        )
        available.update({result_id: current for result_id, current in registered})
    return available


async def get_by_request(db: AsyncSession, request_id: str, user_id: int) -> ChangeResult | None:
    _, row = await get_request_submission(db, request_id, user_id)
    return row


async def get_request_submission(
    db: AsyncSession, request_id: str, user_id: int, *, refresh: bool = False,
) -> tuple[ChangeRequest | None, ChangeResult | None]:
    bound = await get_bound_submission(db, request_id, user_id, refresh=refresh)
    if bound is not None:
        return bound
    legacy = await db.execute(
        select(ChangeResult).where(
            ChangeResult.request_id == request_id,
            ChangeResult.user_id == user_id,
        ).execution_options(populate_existing=refresh)
    )
    return None, legacy.scalar_one_or_none()


async def get_by_id(db: AsyncSession, result_id: int):
    result = await db.execute(select(ChangeResult).where(ChangeResult.id == result_id))
    return result.scalar_one_or_none()


async def list_succeeded_history(
    db: AsyncSession,
    user_id: int,
    *,
    offset: int,
    limit: int,
) -> tuple[list[ChangeResult], int]:
    return await list_for_user(
        db,
        ChangeResult,
        user_id,
        offset=offset,
        limit=limit,
    )


async def get_succeeded_history_by_id(
    db: AsyncSession,
    result_id: int,
    user_id: int,
) -> ChangeResult | None:
    return await get_for_user(db, ChangeResult, result_id, user_id)


async def get_request_binding(db: AsyncSession, request_id: str, user_id: int):
    result = await db.execute(
        select(ChangeRequest).where(
            ChangeRequest.request_id == request_id,
            ChangeRequest.user_id == user_id,
        )
    )
    return result.scalar_one_or_none()


def _merged_request_exists(request_id: str, user_id: int):
    return exists().where(ChangeResult.request_id == request_id, ChangeResult.user_id == user_id, ChangeResult.phase == "MERGED")


async def has_request_record(db: AsyncSession, request_id: str, user_id: int) -> bool:
    bound = exists().where(ChangeRequest.request_id == request_id, ChangeRequest.user_id == user_id)
    return bool(await db.scalar(select(bound | _merged_request_exists(request_id, user_id))))


async def has_merged_request(db: AsyncSession, request_id: str, user_id: int) -> bool:
    return bool(await db.scalar(select(_merged_request_exists(request_id, user_id))))


async def get_bound_submission(
    db: AsyncSession, request_id: str, user_id: int, *, lock: bool = False, refresh: bool = False,
) -> tuple[ChangeRequest, ChangeResult] | None:
    statement = (
        select(ChangeRequest, ChangeResult)
        .join(ChangeResult, ChangeResult.id == ChangeRequest.change_result_id)
        .where(ChangeRequest.request_id == request_id, ChangeRequest.user_id == user_id)
    )
    if lock:
        statement = statement.with_for_update(of=ChangeResult, read=True, key_share=True)
    if lock or refresh:
        statement = statement.execution_options(populate_existing=True)
    result = (await db.execute(statement)).one_or_none()
    if result is None:
        return None
    binding, row = result
    return binding, row


def set_request_fingerprint(binding, fingerprint: str) -> None:
    binding.request_fingerprint = fingerprint


async def try_insert_processing_result(
    db: AsyncSession,
    *,
    request_id: str,
    preparation_key: str,
    submitted_inputs: dict,
    source_model_id: int | None,
    user_id: int,
    owner: str,
    now: datetime,
    before_result_id: str | None,
    before_identity_sha256: str | None,
    after_result_id: str | None,
    after_identity_sha256: str | None,
):
    statement = (
        insert(ChangeResult)
        .values(
            request_id=request_id,
            user_id=user_id,
            before_image_id=submitted_inputs["before_image_id"],
            after_image_id=submitted_inputs["after_image_id"],
            source_model_id=source_model_id,
            before_result_id=before_result_id,
            after_result_id=after_result_id,
            before_identity_sha256=before_identity_sha256,
            after_identity_sha256=after_identity_sha256,
            calculation_version=CALCULATION_VERSION,
            grid_policy_version=GRID_POLICY_VERSION,
            preparation_key=preparation_key,
            orchestration_identity_sha256=None,
            phase="PREPARING",
            submitted_inputs=submitted_inputs,
            status=PROCESSING,
            lease_owner=owner,
            started_at=now,
            heartbeat_at=now,
        )
        .on_conflict_do_nothing(
            index_elements=["user_id", "preparation_key"],
            index_where=text("status = 'PROCESSING'"),
        )
        .returning(ChangeResult)
    )
    return (await db.execute(statement)).scalar_one_or_none()


async def get_processing_result(db: AsyncSession, user_id: int, preparation_key: str):
    active = await db.execute(
        select(ChangeResult).where(
            ChangeResult.user_id == user_id,
            ChangeResult.preparation_key == preparation_key,
            ChangeResult.status == PROCESSING,
        ).with_for_update(read=True)
    )
    return active.scalar_one_or_none()


async def try_insert_request_binding(
    db: AsyncSession,
    *,
    user_id: int,
    request_id: str,
    request_fingerprint: str,
    change_result_id: int,
    retry_of_request_id: str | None,
    before_source: str | None,
    after_source: str | None,
) -> ChangeRequest | None:
    binding_statement = (
        insert(ChangeRequest)
        .values(
            user_id=user_id,
            request_id=request_id,
            request_fingerprint=request_fingerprint,
            change_result_id=change_result_id,
            retry_of_request_id=retry_of_request_id,
            before_source=before_source,
            after_source=after_source,
        )
        .on_conflict_do_nothing(index_elements=["user_id", "request_id"])
        .returning(ChangeRequest)
    )
    return await db.scalar(binding_statement)


async def bind_frozen_identity(
    db: AsyncSession,
    *,
    result_id: int,
    user_id: int,
    owner: str,
    orchestration_identity_sha256: str,
    before_identity_sha256: str,
    after_identity_sha256: str,
    frozen_inputs: dict,
    now: datetime,
) -> tuple[bool, ChangeResult | None]:
    try:
        async with db.begin_nested():
            result = await db.scalar(
                _owned_processing_request_by_id(result_id, user_id, owner).values(
                    orchestration_identity_sha256=orchestration_identity_sha256,
                    before_identity_sha256=before_identity_sha256,
                    after_identity_sha256=after_identity_sha256,
                    frozen_inputs=frozen_inputs,
                    phase="WAITING_BEFORE",
                    heartbeat_at=now,
                ).returning(ChangeResult.id)
            )
            return result is not None, None
    except IntegrityError:
        competing = await db.execute(
            select(ChangeResult).where(
                ChangeResult.user_id == user_id,
                ChangeResult.orchestration_identity_sha256 == orchestration_identity_sha256,
                ChangeResult.status == PROCESSING,
            ).with_for_update(read=True, key_share=True)
        )
        winner = competing.scalar_one()
    rebound = await _rebind_requests(db, _owned_processing_request_by_id(result_id, user_id, owner), result_id, winner.id, now)
    return False, winner if rebound else None


async def reuse_succeeded_result(
    db: AsyncSession,
    *,
    result_id: int,
    user_id: int,
    owner: str,
    orchestration_identity_sha256: str,
    before: ClassificationResult,
    after: ClassificationResult,
    now: datetime,
) -> bool:
    winner_id = await db.scalar(
        select(ChangeResult.id)
        .where(
            ChangeResult.user_id == user_id,
            ChangeResult.orchestration_identity_sha256 == orchestration_identity_sha256,
            ChangeResult.status == SUCCEEDED,
            ChangeResult.before_result_id == before.id,
            ChangeResult.after_result_id == after.id,
        )
        .order_by(ChangeResult.completed_at.desc())
        .limit(1)
        .with_for_update(read=True, key_share=True)
    )
    if winner_id is None:
        return False
    owned = _owned_processing_request_by_id(result_id, user_id, owner).where(
        ChangeResult.before_result_id == before.id,
        ChangeResult.after_result_id == after.id,
        _classification_is_current(user_id, before.id, before.identity_sha256, before.completed_at),
        _classification_is_current(user_id, after.id, after.identity_sha256, after.completed_at),
    )
    return await _rebind_requests(db, owned, result_id, winner_id, now)


async def _rebind_requests(db: AsyncSession, owned, result_id: int, winner_id: int, now: datetime) -> bool:
    # Stop new bindings to the losing result before moving its current requests.
    merged_id = await db.scalar(
        owned.values(
            status=FAILED,
            phase="MERGED",
            completed_at=now,
            heartbeat_at=now,
            error_http_status=409,
            error_code="CHANGE_RESULT_MERGED",
            error_message="这次变化分析已并入已有任务，无需重复提交",
            error_data={"merged_into": winner_id},
        ).returning(ChangeResult.id)
    )
    if merged_id is None:
        return False
    await db.execute(
        update(ChangeRequest)
        .where(ChangeRequest.change_result_id == result_id)
        .values(change_result_id=winner_id)
    )
    return True


async def set_phase(
    db: AsyncSession,
    *,
    result_id: int,
    user_id: int,
    owner: str,
    phase: str,
    now: datetime,
) -> bool:
    changed = await db.execute(
        _owned_processing_request_by_id(result_id, user_id, owner).values(
            phase=phase,
            heartbeat_at=now,
        )
    )
    return changed.rowcount == 1


async def result_ids_for_owner(db: AsyncSession, user_id: int) -> tuple[int, ...]:
    return tuple(await db.scalars(select(ChangeResult.id).where(ChangeResult.user_id == user_id)))


async def has_processing_comparison(db: AsyncSession, user_id: int) -> bool:
    return await db.scalar(select(ChangeResult.id).where(
        ChangeResult.user_id == user_id, ChangeResult.status == PROCESSING,
    ).limit(1)) is not None


async def mark_period_ready(
    db: AsyncSession,
    *,
    result_id: int,
    user_id: int,
    owner: str,
    period: str,
    result,
    now: datetime,
) -> bool:
    await lock_classification_sources(db, user_id, (result.id,))
    values = {
        f"{period}_result_id": result.id,
        f"{period}_identity_sha256": result.identity_sha256,
        "heartbeat_at": now,
    }
    changed = await db.execute(
        _owned_processing_request_by_id(result_id, user_id, owner).values(**values)
    )
    return changed.rowcount == 1


async def list_stale_results(db: AsyncSession, *, now: datetime) -> Sequence[ChangeResult]:
    return (await db.scalars(
        select(ChangeResult).where(
            ChangeResult.status == PROCESSING,
            ChangeResult.heartbeat_at <= now - STALE_AFTER,
        ).order_by(ChangeResult.id)
    )).all()


async def expire_result(
    db: AsyncSession,
    *,
    result_id: int,
    user_id: int,
    now: datetime,
    period_progress: dict,
) -> None:
    await db.execute(
        update(ChangeResult)
        .where(
            ChangeResult.id == result_id,
            ChangeResult.user_id == user_id,
            ChangeResult.status == PROCESSING,
            ChangeResult.heartbeat_at <= now - STALE_AFTER,
        )
        .values(
            status=FAILED,
            phase="FAILED",
            completed_at=now,
            error_http_status=409,
            error_code=CHANGE_RESULT_INTERRUPTED,
            error_message="变化分析已中断，可重试原任务",
            error_data={
                "error_code": CHANGE_RESULT_INTERRUPTED,
                "retryable": True,
                "period_progress": period_progress,
            },
        )
    )


async def heartbeat(request_id: str, user_id: int, owner: str, now: datetime, db):
    result = await db.execute(
        update(ChangeResult)
        .where(
            ChangeResult.request_id == request_id,
            ChangeResult.user_id == user_id,
            ChangeResult.status == PROCESSING,
            ChangeResult.lease_owner == owner,
        )
        .values(heartbeat_at=now)
    )
    return result.rowcount == 1


def _owned_processing_request(request_id: str, user_id: int, owner: str):
    return update(ChangeResult).where(
        ChangeResult.request_id == request_id,
        ChangeResult.user_id == user_id,
        ChangeResult.status == PROCESSING,
        ChangeResult.lease_owner == owner,
    )


def _owned_processing_request_by_id(result_id: int, user_id: int, owner: str):
    return update(ChangeResult).where(
        ChangeResult.id == result_id,
        ChangeResult.user_id == user_id,
        ChangeResult.status == PROCESSING,
        ChangeResult.lease_owner == owner,
    )


async def mark_succeeded(
    db,
    *,
    request_id: str,
    user_id: int,
    owner: str,
    before_result_id: str,
    after_result_id: str,
    before_identity_sha256: str,
    after_identity_sha256: str,
    before_completed_at: datetime,
    after_completed_at: datetime,
    values: dict,
) -> bool:
    changed = await db.execute(
        _owned_processing_request(request_id, user_id, owner)
        .where(
            ChangeResult.before_result_id == before_result_id,
            ChangeResult.after_result_id == after_result_id,
            _classification_is_current(user_id, before_result_id, before_identity_sha256, before_completed_at),
            _classification_is_current(user_id, after_result_id, after_identity_sha256, after_completed_at),
        )
        .values(**values)
    )
    return changed.rowcount == 1


def _classification_is_current(user_id: int, result_id: str, identity_sha256: str, completed_at: datetime):
    return exists().where(
        ClassificationResult.id == result_id,
        ClassificationResult.user_id == user_id,
        ClassificationResult.status == CLASSIFICATION_SUCCEEDED,
        ClassificationResult.identity_sha256 == identity_sha256,
        ClassificationResult.completed_at == completed_at,
    )


async def mark_failed(
    db,
    *,
    request_id,
    user_id,
    owner,
    http_status,
    error_code,
    message,
    error_data,
    now,
) -> bool:
    changed = await db.execute(
        _owned_processing_request(request_id, user_id, owner).values(
            status=FAILED,
            phase="FAILED",
            heartbeat_at=now,
            completed_at=now,
            error_http_status=http_status,
            error_code=error_code,
            error_message=message[:4000],
            error_data=error_data,
        )
    )
    return changed.rowcount == 1
