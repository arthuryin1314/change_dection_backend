"""User requests to stop or regenerate a saved comparison's map."""

from datetime import datetime, timezone
from uuid import UUID, uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from crud.change import results as comparisons
from crud.change import mapping as mapping_crud
from crud.notifications.operations import lock_recipient
from models.change_results import ChangeMappingRequest, ChangeResult
from schemas.change.contracts import RegenerateChangeMappingRequest
from schemas.change.status import ACTIVE_MAPPING_STATES
from schemas.notifications.contracts import NotificationChangeMappingTarget, NotificationTarget
from services.change.errors import ChangeResultError
from services.change.mapping import mapping_attempt_id, mapping_details, mapping_status, matrix_ready
from services.change.mapping_execution import MAPPING_OPERATION, signal_mapping_stop
from services.change.orchestration import schedule_change_orchestration
from services.change.results import serialize_request
from services.notifications.operations import register_operation


async def _lock_owned_history(db: AsyncSession, user_id: int, result_id: int) -> ChangeResult:
    if not await lock_recipient(db, user_id):
        raise ChangeResultError(404, "历史记录不存在或无权访问")
    row = await comparisons.get_history_by_id(db, result_id, user_id, lock=True)
    if row is None or not matrix_ready(row):
        raise ChangeResultError(404, "历史记录不存在或无权访问")
    return row


async def request_stop(db: AsyncSession, user_id: int, result_id: int, expected: UUID) -> dict:
    row = await _lock_owned_history(db, user_id, result_id)
    active = mapping_status(row) in ACTIVE_MAPPING_STATES
    current = mapping_attempt_id(row)
    if active and expected != current:
        raise ChangeResultError(409, "制图批次已变化，请核对当前进度。", {"error_code": "CHANGE_MAPPING_ATTEMPT_CHANGED"})
    if active and row.mapping_status != "STOPPING":
        mapping_crud.request_stop(row, datetime.now(timezone.utc))
    await db.commit()
    if active:
        signal_mapping_stop(row.id, row.lease_owner)
        schedule_change_orchestration(row.id, user_id, row.lease_owner)
    return await _latest_result(db, row)


async def regenerate(db: AsyncSession, user_id: int, result_id: int, payload: RegenerateChangeMappingRequest) -> dict:
    observed = await comparisons.get_history_by_id(db, result_id, user_id)
    observed_attempt = mapping_attempt_id(observed) if observed is not None else None
    can_regenerate = observed is not None and (await mapping_details(observed))["mapping_can_regenerate"]
    row = await _lock_owned_history(db, user_id, result_id)
    request = await mapping_crud.get_request(db, user_id, payload.request_id)
    if request is not None:
        if request.result_id != result_id or request.expected_attempt_id != payload.expected_mapping_attempt_id:
            raise ChangeResultError(409, "这个补图请求编号已用于其他操作。", {"error_code": "CHANGE_MAPPING_REQUEST_CONFLICT"})
        await db.commit()
        return await _latest_result(db, row, disposition="REPLAYED", request=request)

    current = mapping_attempt_id(row)
    status = mapping_status(row)
    should_schedule = False
    if status in ACTIVE_MAPPING_STATES or current != payload.expected_mapping_attempt_id:
        disposition = "MERGED"
    elif status == "LEGACY_NO_MAP":
        raise ChangeResultError(409, "这条历史原本只有转移矩阵，没有可补的转移图。", {"error_code": "CHANGE_MAPPING_NOT_AVAILABLE"})
    elif can_regenerate and current == observed_attempt:
        operation_id = await register_operation(db, operation_type=MAPPING_OPERATION, initiator_id=user_id)
        current = operation_id
        mapping_crud.start_regeneration(row, current, operation_id, uuid4().hex, datetime.now(timezone.utc))
        should_schedule = True
        disposition = "ACCEPTED"
    else:
        disposition = "REUSED"

    request = mapping_crud.add_request(db,
        user_id=user_id, request_id=payload.request_id, result_id=result_id,
        expected_attempt_id=payload.expected_mapping_attempt_id, attempt_id=current,
    )
    await db.commit()
    if should_schedule:
        schedule_change_orchestration(row.id, user_id, row.lease_owner)
    return await _latest_result(db, row, disposition=disposition, request=request)


async def _latest_result(
    db: AsyncSession, row: ChangeResult, *, disposition: str | None = None, request: ChangeMappingRequest | None = None,
) -> dict:
    binding, fresh = await comparisons.get_request_submission(db, row.request_id, row.user_id, refresh=True)
    if fresh is None:
        raise ChangeResultError(404, "历史记录已不存在，请刷新列表。")
    data = await serialize_request(db, fresh, fresh.request_id, binding)
    if request is not None:
        data["mapping_request_id"] = str(request.request_id)
        data["mapping_request_disposition"] = disposition
        data["mapping_request_attempt_id"] = str(request.attempt_id) if request.attempt_id is not None else None
    return data


async def resolve_mapping_notification(db: AsyncSession, result_id: int, user_id: int) -> NotificationChangeMappingTarget | NotificationTarget:
    row = await comparisons.get_history_by_id(db, result_id, user_id)
    if row is None or not matrix_ready(row):
        return NotificationTarget(status="deleted")
    return NotificationChangeMappingTarget(change_result_id=row.id)
