import logging
import os
import shutil
from collections import defaultdict
from collections.abc import Collection, Sequence
from contextlib import nullcontext
from pathlib import Path
from typing import cast

from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from crud.change.results import lock_classification_staging
from crud.history import deletion as history_crud
from models.binary_change_results import BinaryChangeResult
from models.change_results import ChangeResult
from models.classification_results import ClassificationResult
from schemas.history.contracts import HistoryDeletionKind
from services.change import orchestration
from services.resource import cleanup
from utils.gis.classification_result_lock import classification_result_lock
from utils.security.jwt_utils import create_history_deletion_token, verify_history_deletion_token


IDENTIFICATION_STORAGE_ROOT = Path(
    os.environ.get("CLASSIFICATION_RESULT_DIR", "uploads/classification_results")
)
logger = logging.getLogger(__name__)


async def _identification_references(db: AsyncSession, user_id: int, result_ids: Collection[str | int]):
    rows = await history_crud.list_identification_references(db, result_ids)
    references: dict[str | int, list[dict]] = defaultdict(list)
    for change_id, owner_id, before_id, after_id, staged_before_id, staged_after_id, before_name, after_name in rows:
        for result_id in {before_id, after_id, staged_before_id, staged_after_id}.intersection(result_ids):
            related = references[result_id]
            if owner_id == user_id:
                related.append({
                    "result_id": change_id,
                    "before_image_name": before_name,
                    "after_image_name": after_name,
                })
    return references


async def _select_candidates(
    db: AsyncSession, user_id: int, history: HistoryDeletionKind, result_ids: Sequence[str | int], *, lock: bool,
):
    model = ClassificationResult if history == "identification" else ChangeResult
    if history == "identification":
        primary_ids = result_ids
        binary_ids = []
    else:
        primary_ids = [result_id for result_id in result_ids if isinstance(result_id, int)]
        binary_ids = [result_id.removeprefix("binary:") for result_id in result_ids if isinstance(result_id, str)]

    owned: dict[str | int, ClassificationResult | ChangeResult | BinaryChangeResult] = {}
    if primary_ids:
        primary = await history_crud.list_owned_succeeded(db, model, user_id, primary_ids, lock=lock)
        owned.update((cast(str | int, row.id), row) for row in primary)
    if binary_ids:
        binary = await history_crud.list_owned_succeeded_binary(db, user_id, binary_ids, lock=lock)
        owned.update((f"binary:{row.id}", row) for row in binary)
    references = await _identification_references(db, user_id, owned) if owned and history == "identification" else {}

    candidates = []
    excluded: list[dict] = []
    for result_id in dict.fromkeys(result_ids):
        if result_id not in owned:
            excluded.append({"result_id": result_id, "reason": "NOT_AVAILABLE", "references": []})
        elif result_id in references:
            excluded.append({"result_id": result_id, "reason": "REFERENCED", "references": references[result_id]})
        else:
            candidates.append((result_id, owned[result_id]))
    return candidates, excluded


async def preview_history_deletion(
    db: AsyncSession, user_id: int, history: HistoryDeletionKind, result_ids: Sequence[str | int],
):
    candidates, excluded = await _select_candidates(db, user_id, history, result_ids, lock=False)
    deletable_ids = [result_id for result_id, _ in candidates]
    confirmation_token = create_history_deletion_token(user_id, history, deletable_ids) if deletable_ids else None
    return {"deletable_ids": deletable_ids, "excluded": excluded, "confirmation_token": confirmation_token}


def _remove_result_files(history: HistoryDeletionKind, roots: tuple[Path, ...], result_ids: list[str | int]):
    for result_id in result_ids:
        for storage_root in roots:
            try:
                root = storage_root.resolve()
                target = root / str(result_id)
                if target.parent != root or target.resolve() != target:
                    raise ValueError("历史结果目录不属于该记录")
                if not target.is_dir():
                    continue
                lock = classification_result_lock(target) if history == "identification" else nullcontext()
                with lock:
                    shutil.rmtree(target)
            except FileNotFoundError:
                continue
            except (OSError, RuntimeError, ValueError):
                logger.exception("历史记录已删除，专属文件清理失败 history=%s result_id=%s", history, result_id)


async def confirm_history_deletion(
    db: AsyncSession, user_id: int, history: HistoryDeletionKind, token: str,
):
    storage_roots = (
        (IDENTIFICATION_STORAGE_ROOT,) if history == "identification"
        else (orchestration.artifact_root(), orchestration.SNAPSHOT_ROOT)
    )
    result_ids = verify_history_deletion_token(token, user_id, history)
    if history == "identification":
        await lock_classification_staging(db, user_id)
    candidates, skipped = await _select_candidates(db, user_id, history, result_ids, lock=True)
    binary_ids = tuple(row.id for _, row in candidates if isinstance(row, BinaryChangeResult))
    binary_cleanup = cleanup.prepare_binary_history_cleanup(user_id, binary_ids) if binary_ids else None
    await history_crud.delete_results(db, (row for _, row in candidates))
    deleted_ids = [result_id for result_id, _ in candidates]
    primary_ids = [result_id for result_id, row in candidates if not isinstance(row, BinaryChangeResult)]
    await db.commit()
    if primary_ids:
        await run_in_threadpool(_remove_result_files, history, storage_roots, primary_ids)
    if binary_cleanup is not None:
        await cleanup.finish_binary_history_cleanup(binary_cleanup)
    return {"deleted_ids": deleted_ids, "skipped": skipped}
