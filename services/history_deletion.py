import logging
import shutil
from collections import defaultdict
from contextlib import nullcontext
from pathlib import Path
from typing import Annotated, Literal

from pydantic import BaseModel, Field
from sqlalchemy import case, func, select
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from crud.change_results import lock_classification_staging
from models.binary_change_results import BinaryChangeResult
from models.change_results import ChangeResult
from models.classification_results import ClassificationResult
from models.inference_jobs import InferenceJob
from router.image import image_lifecycle
from utils.gis.classification_result_lock import classification_result_lock
from utils.security.jwt_utils import create_history_deletion_token, verify_history_deletion_token


History = Literal["identification", "classification"]
logger = logging.getLogger(__name__)
IdentificationId = Annotated[str, Field(strict=True, min_length=1, max_length=32)]
ComparisonId = Annotated[int, Field(strict=True, gt=0, le=2**63 - 1)]
BinaryHistoryId = Annotated[str, Field(strict=True, pattern=r"^binary:[0-9a-f]{32}$")]


class IdentificationDeletionPreview(BaseModel):
    result_ids: list[IdentificationId] = Field(min_length=1, max_length=100)


class ComparisonDeletionPreview(BaseModel):
    result_ids: list[ComparisonId | BinaryHistoryId] = Field(min_length=1, max_length=100)


class HistoryDeletionConfirmation(BaseModel):
    confirmation_token: str = Field(min_length=1, max_length=8192)


def _snapshot_name(period: str):
    snapshot = getattr(ChangeResult, f"{period}_snapshot")
    return func.coalesce(
        snapshot["source"]["image"]["name"].as_string(),
        ChangeResult.submitted_inputs["snapshot_metadata"][period]["name"].as_string(),
    )


async def _identification_references(db: AsyncSession, user_id: int, result_ids):
    before, after = ChangeResult.before_result_id, ChangeResult.after_result_id
    processing = ChangeResult.status == "PROCESSING"
    staged_before = case((processing, ChangeResult.submitted_inputs["before"]["result_id"].as_string()))
    staged_after = case((processing, ChangeResult.submitted_inputs["after"]["result_id"].as_string()))
    sources = (before, after, staged_before, staged_after)
    rows = await db.execute(select(
        ChangeResult.id, ChangeResult.user_id, *sources, _snapshot_name("before"), _snapshot_name("after"),
    ).where(
        ChangeResult.status.in_(("PROCESSING", "SUCCEEDED")),
        before.in_(result_ids) | after.in_(result_ids) | staged_before.in_(result_ids) | staged_after.in_(result_ids),
    ).order_by(ChangeResult.id))
    references = defaultdict(list)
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
    db: AsyncSession, user_id: int, history: History, result_ids: list[str | int], *, lock: bool,
):
    model = ClassificationResult if history == "identification" else ChangeResult
    if history == "identification":
        primary_ids = result_ids
        binary_ids = []
    else:
        primary_ids = [result_id for result_id in result_ids if isinstance(result_id, int)]
        binary_ids = [result_id.removeprefix("binary:") for result_id in result_ids if isinstance(result_id, str)]

    owned = {}
    if primary_ids:
        statement = select(model).where(
            model.id.in_(primary_ids), model.user_id == user_id, model.status == "SUCCEEDED",
        ).order_by(model.id)
        if lock:
            statement = statement.with_for_update()
        owned.update((row.id, row) for row in await db.scalars(statement))
    if binary_ids:
        binary_statement = select(BinaryChangeResult).join(
            InferenceJob, InferenceJob.binary_result_id == BinaryChangeResult.id,
        ).where(
            BinaryChangeResult.id.in_(binary_ids), BinaryChangeResult.user_id == user_id,
            InferenceJob.status == "SUCCEEDED",
        ).order_by(BinaryChangeResult.id)
        if lock:
            binary_statement = binary_statement.with_for_update(of=BinaryChangeResult)
        owned.update((f"binary:{row.id}", row) for row in await db.scalars(binary_statement))
    references = await _identification_references(db, user_id, owned) if owned and history == "identification" else {}

    candidates = []
    excluded = []
    for result_id in dict.fromkeys(result_ids):
        if result_id not in owned:
            excluded.append({"result_id": result_id, "reason": "NOT_AVAILABLE", "references": []})
        elif result_id in references:
            excluded.append({"result_id": result_id, "reason": "REFERENCED", "references": references[result_id]})
        else:
            candidates.append((result_id, owned[result_id]))
    return candidates, excluded


async def preview_history_deletion(db: AsyncSession, user_id: int, history: History, result_ids):
    candidates, excluded = await _select_candidates(db, user_id, history, result_ids, lock=False)
    deletable_ids = [result_id for result_id, _ in candidates]
    confirmation_token = create_history_deletion_token(user_id, history, deletable_ids) if deletable_ids else None
    return {"deletable_ids": deletable_ids, "excluded": excluded, "confirmation_token": confirmation_token}


def _remove_result_files(history: History, roots: tuple[Path, ...], result_ids: list[str | int]):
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
    db: AsyncSession, user_id: int, history: History, token: str, storage_roots: tuple[Path, ...],
):
    result_ids = verify_history_deletion_token(token, user_id, history)
    if history == "identification":
        await lock_classification_staging(db, user_id)
    candidates, skipped = await _select_candidates(db, user_id, history, result_ids, lock=True)
    binary_ids = tuple(row.id for _, row in candidates if isinstance(row, BinaryChangeResult))
    if binary_ids:
        binary_cleanup = image_lifecycle.prepare_binary_history_cleanup(user_id, binary_ids)
    for _, row in candidates:
        await db.delete(row)
    deleted_ids = [result_id for result_id, _ in candidates]
    primary_ids = [result_id for result_id, row in candidates if not isinstance(row, BinaryChangeResult)]
    await db.commit()
    if primary_ids:
        await run_in_threadpool(_remove_result_files, history, storage_roots, primary_ids)
    if binary_ids:
        await image_lifecycle.finish_binary_history_cleanup(binary_cleanup)
    return {"deleted_ids": deleted_ids, "skipped": skipped}
