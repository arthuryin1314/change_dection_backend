import asyncio
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts import closure
from crud.binary_change.tasks import unfinished_results_and_repairs
from crud.change.results import list_classification_sources_in_use, unfinished_comparison_and_mapping_ids
from crud.identification.results import try_area_guard, unfinished_results
from crud.image import records as crud_images
from crud.image.map_publications import pending_image_ids
from crud.personal_tasks.attempts import list_owner_current_attempts
from models.images import Image
from schemas.image.upload_id import UploadId
from services.exports.account_closure import account_closure_blockers as export_blockers
from services.image import upload_receipts, upload_sessions
from services.resource import recovery


@dataclass
class ClosureWork:
    blockers: list[dict]
    images: list[Image]
    scope: dict[str, list[tuple]]
    upload_storage_ids: list[UploadId]


async def inspect(db: AsyncSession, user_id: int, *, closing: bool = False) -> ClosureWork:
    items: dict[str, Sequence[str | int | None]] = dict(await _unfinished_inference_and_comparisons(db, user_id))
    items["map_publication"] = await pending_image_ids(db, user_id)
    uploads = await upload_receipts.inspect_account_closure(db, user_id)
    items["image_upload"] = uploads.blocked_upload_ids
    items.update(await export_blockers(db, user_id))
    items["cleanup"] = [
        *items.get("cleanup", ()),
        *await asyncio.to_thread(recovery.unresolved_account_operations, user_id),
        *uploads.unresolved_ids,
    ]
    if closing:
        area_idle = await try_area_guard(db, user_id, scanning=False)
    else:
        # A preview only samples the running scans and immediately releases its lock.
        async with db.begin_nested() as probe:
            area_idle = await try_area_guard(db, user_id, scanning=False)
            await probe.rollback()
    if not area_idle:
        items["identification_area_scan"] = [None]

    blockers = [blocker(kind, entries) for kind, entries in items.items() if entries]
    images = await crud_images.images_for_owner(db, user_id, lock=closing and not blockers)
    scope = await closure.owned_scope(db, user_id)
    return ClosureWork(blockers, images, scope, uploads.storage_ids)


async def unresolved_after_delete(user_id: int) -> list[str]:
    return [
        *await asyncio.to_thread(recovery.unresolved_account_operations, user_id),
        *await asyncio.to_thread(upload_sessions.unresolved_account_upload_ids, user_id),
    ]


def blocker(kind: str, entries: Sequence[str | int | None]) -> dict:
    if kind == "image_upload":
        targets = [{"type": "upload", "id": entry} for entry in entries if isinstance(entry, str)]
    else:
        target_kind = "image" if kind == "map_publication" else "task"
        numeric_ids = sorted({entry for entry in entries if isinstance(entry, int)})
        targets = [{"type": target_kind, "id": str(entry)} for entry in numeric_ids]
    return {"kind": kind, "count": len(entries), "targets": targets}


async def _unfinished_inference_and_comparisons(
    db: AsyncSession, user_id: int,
) -> dict[str, list[str | int | None]]:
    """Link blocking work to its personal task when the work has an entry in the task center."""
    working = ("PROCESSING", "STOPPING")
    identification_work = await unfinished_results(db, user_id)
    binary_work, repair_work = await unfinished_results_and_repairs(db, user_id)
    identifications = [result_id for result_id, _, status in identification_work if status != "SUCCEEDED"]
    binaries = [result_id for result_id, _, status in binary_work if status != "SUCCEEDED"]
    repairs = [task_id for task_id, _, status in repair_work if status != "SUCCEEDED"]
    pending_cleanup = sorted({
        job_id for _, job_id, status in (*identification_work, *binary_work, *repair_work)
        if status == "SUCCEEDED" and job_id is not None
    })
    comparisons, mappings = await unfinished_comparison_and_mapping_ids(db, user_id)
    result_ids = {
        "identification": identifications,
        "binary_change": binaries,
        "classification_change": [str(result_id) for result_id in comparisons],
        "classification_mapping": [str(result_id) for result_id in mappings],
    }
    tasks = await list_owner_current_attempts(db, user_id, (
        "identification", "binary_change", "classification_change", "binary_repair",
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

    blockers: dict[str, list[str | int | None]] = {}
    for kind, ids in result_ids.items():
        task_kind = "classification_change" if kind == "classification_mapping" else kind
        blocked_tasks = [task for identity in ids for task in task_ids.get((task_kind, identity), [None])]
        if blocked_tasks:
            blockers[kind] = blocked_tasks

    if repairs:
        blockers["binary_repair"] = list(repairs)
    if pending_cleanup:
        blockers["cleanup"] = list(pending_cleanup)
    for kind, active_task_ids in active_tasks.items():
        matching = blockers.setdefault(kind, [])
        covered = set(matching)
        if kind == "classification_change":
            covered.update(blockers.get("classification_mapping", []))
        matching.extend(sorted(active_task_ids - covered))
    return blockers
