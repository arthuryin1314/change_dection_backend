from collections.abc import Sequence
from datetime import datetime, timedelta

from sqlalchemy import ColumnElement, String, cast, delete, exists, func, or_, select, text, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import aliased

from models.change_results import (
    ChangeRequest, ChangeResult, DELETED_REQUEST_FINGERPRINT, comparison_has_history, comparison_has_saved_matrix,
    comparison_history_timestamp,
)
from models.classification_results import ClassificationResult
from schemas.change.status import ACTIVE_MAPPING_STATES, FAILED, PROCESSING, SUCCEEDED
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


async def get_by_id(db: AsyncSession, result_id: int, *, lock: bool = False) -> ChangeResult | None:
    query = select(ChangeResult).where(ChangeResult.id == result_id)
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(query)


async def list_history(
    db: AsyncSession,
    user_id: int,
    *,
    offset: int,
    limit: int,
) -> tuple[list[ChangeResult], int]:
    filters = (ChangeResult.user_id == user_id, comparison_has_history())
    total = await db.scalar(select(func.count()).select_from(ChangeResult).where(*filters))
    rows = await db.scalars(select(ChangeResult).where(*filters).order_by(
        comparison_history_timestamp().desc().nulls_last(), ChangeResult.id.desc(),
    ).offset(offset).limit(limit))
    return list(rows), total


async def get_history_by_id(
    db: AsyncSession,
    result_id: int,
    user_id: int,
    *,
    lock: bool = False,
) -> ChangeResult | None:
    query = select(ChangeResult).where(
        ChangeResult.id == result_id, ChangeResult.user_id == user_id, comparison_has_history(),
    )
    if lock:
        query = query.with_for_update().execution_options(populate_existing=True)
    return await db.scalar(query)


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
) -> tuple[ChangeRequest, ChangeResult | None] | None:
    statement = (
        select(ChangeRequest, ChangeResult)
        .join(ChangeResult, ChangeResult.id == ChangeRequest.change_result_id, isouter=not lock)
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


async def mark_submissions_deleted(
    db: AsyncSession, user_id: int, result_ids: Sequence[int], *, retire_redirected_retries: bool = False,
) -> None:
    # Legacy results created before request bindings were available still have a primary number.
    await db.execute(insert(ChangeRequest).from_select(
        ["user_id", "request_id", "request_fingerprint", "change_result_id"],
        select(ChangeResult.user_id, ChangeResult.request_id, text("'legacy:deleted'"), ChangeResult.id).where(
            ChangeResult.user_id == user_id, ChangeResult.id.in_(result_ids),
        ),
    ).on_conflict_do_nothing(index_elements=["user_id", "request_id"]))
    retired_requests = select(ChangeRequest.request_id).where(
        ChangeRequest.user_id == user_id, ChangeRequest.change_result_id.in_(result_ids),
    )
    retry_can_retire: ColumnElement[bool] = ChangeRequest.change_result_id.is_(None)
    if retire_redirected_retries:
        # A retry that merged into another task can lose its receipt while the winning request survives.
        retry_can_retire = ~select(ChangeResult.id).where(
            ChangeResult.id == ChangeRequest.change_result_id, ChangeResult.user_id == user_id,
            ChangeResult.request_id == ChangeRequest.request_id,
        ).correlate(ChangeRequest).exists()
    await db.execute(update(ChangeRequest).where(
        ChangeRequest.user_id == user_id,
        ChangeRequest.change_result_id.in_(result_ids) | (
            retry_can_retire & ChangeRequest.retry_of_request_id.in_(retired_requests)
        ),
    ).values(change_result_id=None, request_fingerprint=DELETED_REQUEST_FINGERPRINT, retry_of_request_id=None,
             before_source=None, after_source=None, unaccepted_inputs_sha256=None, selection=None))


async def related_failed_attempts(db: AsyncSession, user_id: int, result_ids: Sequence[int]) -> Sequence[int]:
    # Only walk through failed results so an independent live or successful result keeps its own history.
    return (await db.scalars(text("""
        WITH RECURSIVE links (attempt_id, parent_id) AS (
            SELECT child.change_result_id, parent.change_result_id
            FROM change_requests child
            JOIN change_requests parent ON parent.user_id = child.user_id
                AND parent.request_id = child.retry_of_request_id
            JOIN change_results attempt ON attempt.id = child.change_result_id
                AND attempt.user_id = child.user_id AND attempt.request_id = child.request_id
            WHERE child.user_id = :user_id
                AND child.change_result_id IS NOT NULL AND parent.change_result_id IS NOT NULL
            UNION
            SELECT id, (error_data->>'merged_into')::bigint FROM change_results
            WHERE user_id = :user_id AND phase = 'MERGED'
        ), attempts (id) AS (
            SELECT unnest(CAST(:result_ids AS bigint[]))
            UNION
            SELECT related.id FROM attempts
            JOIN links ON attempts.id IN (links.attempt_id, links.parent_id)
            JOIN change_results related
                ON related.id = CASE WHEN attempts.id = links.attempt_id THEN links.parent_id ELSE links.attempt_id END
                AND related.user_id = :user_id AND related.status = 'FAILED' AND related.mapping_status IS NULL
        )
        SELECT id FROM attempts WHERE id <> ALL(CAST(:result_ids AS bigint[])) ORDER BY id
    """), {"user_id": user_id, "result_ids": list(result_ids)})).all()


async def delete_removable_attempts(db: AsyncSession, user_id: int, result_ids: Sequence[int]) -> None:
    await db.execute(delete(ChangeResult).where(
        ChangeResult.id.in_(result_ids), ChangeResult.user_id == user_id, ChangeResult.status.in_((FAILED, "CANCELLED", "STOPPED")),
        ~comparison_has_saved_matrix(),
    ))


async def list_comparison_removal_rows(
    db: AsyncSession, user_id: int, result_ids: Sequence[int], *, lock: bool,
) -> Sequence[ChangeResult]:
    # Follow incoming merges only. A losing placeholder never owns the winning task.
    scope = select(ChangeResult.id).where(
        ChangeResult.user_id == user_id, ChangeResult.id.in_(result_ids),
    ).cte("comparison_removal_rows", recursive=True)
    scope = scope.union(select(ChangeResult.id).join(
        scope, ChangeResult.error_data["merged_into"].as_string() == cast(scope.c.id, String),
    ).where(ChangeResult.user_id == user_id, ChangeResult.phase == "MERGED"))
    query = select(ChangeResult).where(ChangeResult.id.in_(select(scope.c.id))).order_by(ChangeResult.id)
    if lock:
        query = query.with_for_update()
    return (await db.scalars(query)).all()


def comparison_has_reference_owner() -> ColumnElement[bool]:
    # The merge still owns its period computation when a separate removal retires the receipt.
    winner = aliased(ChangeResult)
    kept_winner = select(winner.id).where(
        winner.user_id == ChangeResult.user_id,
        cast(winner.id, String) == ChangeResult.error_data["merged_into"].as_string(),
    ).correlate(ChangeResult).exists()
    return or_(ChangeResult.phase != "MERGED", kept_winner)


async def list_classification_sources_in_use(
    db: AsyncSession, user_id: int, result_ids: set[str], *, excluding: Sequence[int] = (), processing_only: bool = False,
) -> set[str]:
    sources = (
        ChangeResult.before_result_id, ChangeResult.after_result_id,
        ChangeResult.submitted_inputs["before"]["result_id"].as_string(),
        ChangeResult.submitted_inputs["after"]["result_id"].as_string(),
    )
    owner = ChangeResult.status == PROCESSING if processing_only else comparison_has_reference_owner()
    rows = await db.execute(select(*sources).where(
        ChangeResult.user_id == user_id, owner, ChangeResult.id.not_in(excluding),
        or_(*(source.in_(result_ids) for source in sources)),
    ))
    return {source for row in rows for source in row if source in result_ids}


def set_request_fingerprint(binding, fingerprint: str) -> None:
    binding.request_fingerprint = fingerprint


def bind_resubmitted_request(binding: ChangeRequest, result_id: int, period_sources: tuple[str | None, str | None]) -> None:
    binding.change_result_id = result_id
    binding.unaccepted_inputs_sha256 = None
    binding.before_source, binding.after_source = period_sources


async def disable_resubmission(db: AsyncSession, user_id: int, request_id: str, rejection: dict | None = None) -> None:
    await db.execute(update(ChangeRequest).where(
        ChangeRequest.user_id == user_id, ChangeRequest.request_id == request_id,
        ChangeRequest.change_result_id.is_(None), ChangeRequest.unaccepted_inputs_sha256.is_not(None),
    ).values(unaccepted_inputs_sha256=None, selection={"rejection": rejection} if rejection is not None else None))


async def try_insert_processing_result(
    db: AsyncSession,
    *,
    request_id: str,
    preparation_key: str,
    submitted_inputs: dict,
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


async def get_reuse_candidate(db: AsyncSession, user_id: int, identity: str) -> ChangeResult | None:
    return await db.scalar(select(ChangeResult).where(
        ChangeResult.user_id == user_id, ChangeResult.orchestration_identity_sha256 == identity,
        ChangeResult.status == SUCCEEDED, ChangeResult.calculated_at.is_not(None),
        func.json_typeof(ChangeResult.matrix_m2) == "array",
    ).order_by(ChangeResult.completed_at.desc()).limit(1))


async def lock_partial_matrix(
    db: AsyncSession, user_id: int, identity: str, before_identity: str, after_identity: str, model_version_id: int,
    *, damaged_result_id: int | None = None,
) -> ChangeResult | None:
    candidate = ChangeResult.status != SUCCEEDED
    if damaged_result_id is not None:
        candidate = candidate | (ChangeResult.id == damaged_result_id)
    return await db.scalar(select(ChangeResult).where(
        ChangeResult.user_id == user_id,
        ChangeResult.orchestration_identity_sha256 == identity,
        ChangeResult.before_identity_sha256 == before_identity,
        ChangeResult.after_identity_sha256 == after_identity,
        ChangeResult.submitted_inputs["model"]["version_id"].as_integer() == model_version_id,
        candidate,
        comparison_has_saved_matrix(),
    ).order_by(ChangeResult.calculated_at.desc(), ChangeResult.id.desc()).limit(1).with_for_update(read=True))


async def lock_direct_reuse(
    db: AsyncSession, user_id: int, result_id: int, identity: str, before_id: str, after_id: str,
) -> ChangeResult | None:
    return await db.scalar(select(ChangeResult).where(
        ChangeResult.id == result_id, ChangeResult.user_id == user_id, ChangeResult.status == SUCCEEDED,
        ChangeResult.orchestration_identity_sha256 == identity,
        ChangeResult.before_result_id == before_id, ChangeResult.after_result_id == after_id,
    ).with_for_update(read=True, key_share=True))


async def try_insert_request_binding(
    db: AsyncSession,
    *,
    user_id: int,
    request_id: str,
    request_fingerprint: str,
    change_result_id: int | None,
    retry_of_request_id: str | None,
    before_source: str | None,
    after_source: str | None,
    unaccepted_inputs_sha256: str | None = None,
    selection: dict | None = None,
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
            selection=selection,
            unaccepted_inputs_sha256=unaccepted_inputs_sha256,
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
    candidate_id: int,
    orchestration_identity_sha256: str,
    before: ClassificationResult,
    after: ClassificationResult,
    now: datetime,
) -> bool:
    winner_id = await db.scalar(
        select(ChangeResult.id)
        .where(
            ChangeResult.id == candidate_id,
            ChangeResult.user_id == user_id,
            ChangeResult.orchestration_identity_sha256 == orchestration_identity_sha256,
            ChangeResult.status == SUCCEEDED,
            ChangeResult.calculated_at.is_not(None), func.json_typeof(ChangeResult.matrix_m2) == "array",
            _same_classification_artifacts(user_id, ChangeResult.before_result_id, before),
            _same_classification_artifacts(user_id, ChangeResult.after_result_id, after),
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


def _same_classification_artifacts(user_id, historical_id, current: ClassificationResult):
    return exists().where(
        ClassificationResult.id == historical_id,
        ClassificationResult.user_id == user_id,
        ClassificationResult.status == SUCCEEDED,
        ClassificationResult.source_image_id == current.source_image_id,
        ClassificationResult.identity_sha256 == current.identity_sha256,
        ClassificationResult.classes_path == current.classes_path,
        ClassificationResult.valid_mask_path == current.valid_mask_path,
    )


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


async def unfinished_comparison_and_mapping_ids(db: AsyncSession, user_id: int) -> tuple[list[int], list[int]]:
    mapping = ChangeResult.mapping_status.in_(ACTIVE_MAPPING_STATES)
    rows = await db.execute(select(ChangeResult.id, mapping).where(
        ChangeResult.user_id == user_id, or_(ChangeResult.status.in_((PROCESSING, "STOPPING")), mapping),
    ))
    comparisons, mappings = [], []
    for result_id, is_mapping in rows:
        (mappings if is_mapping else comparisons).append(result_id)
    return comparisons, mappings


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


async def list_recoverable_results(db: AsyncSession, *, last_update_before: datetime | None) -> Sequence[ChangeResult]:
    statement = select(ChangeResult).where(ChangeResult.status == PROCESSING).order_by(ChangeResult.id)
    if last_update_before is not None:
        statement = statement.where(ChangeResult.heartbeat_at <= last_update_before)
    return (await db.scalars(statement)).all()


async def take_over_processing_result(
    db: AsyncSession,
    *,
    previous: ChangeResult,
    owner: str,
) -> bool:
    changed = await db.scalar(
        _owned_processing_request_by_id(previous.id, previous.user_id, previous.lease_owner)
        .where(ChangeResult.heartbeat_at == previous.heartbeat_at,
               ChangeResult.mapping_status.is_not_distinct_from(previous.mapping_status))
        .values(lease_owner=owner, **({"mapping_status": "RECOVERY_PENDING"}
                                    if previous.mapping_status == "RUNNING" else {}))
        .returning(ChangeResult.id)
    )
    return changed is not None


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


def _owned_publication(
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
):
    return _owned_processing_request(request_id, user_id, owner).where(
        ChangeResult.before_result_id == before_result_id,
        ChangeResult.after_result_id == after_result_id,
        _classification_is_current(user_id, before_result_id, before_identity_sha256, before_completed_at),
        _classification_is_current(user_id, after_result_id, after_identity_sha256, after_completed_at),
    )


async def commit_matrix(
    db: AsyncSession, *, row: ChangeResult, owner: str, before, after, values: dict,
) -> bool:
    result = _owned_publication(
        request_id=row.request_id, user_id=row.user_id, owner=owner,
        before_result_id=before.id, after_result_id=after.id,
        before_identity_sha256=before.identity_sha256, after_identity_sha256=after.identity_sha256,
        before_completed_at=before.completed_at, after_completed_at=after.completed_at,
    ).where(~comparison_has_saved_matrix())
    changed = await db.execute(result.values(**values))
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
    partial: bool = False,
) -> bool:
    matrix = comparison_has_saved_matrix() if partial else ~comparison_has_saved_matrix()
    changed = await db.execute(
        _owned_processing_request(request_id, user_id, owner).where(matrix).values(
            status=FAILED,
            phase="FAILED",
            heartbeat_at=now,
            completed_at=now,
            error_http_status=http_status,
            error_code=error_code,
            error_message=message[:4000],
            error_data=error_data,
            **({"mapping_status": "FAILED"} if partial else {}),
        )
    )
    return changed.rowcount == 1
