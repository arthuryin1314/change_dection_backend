"""Submit a durable binary change task pinned to an immutable model version."""
from hashlib import sha256
import json

from sqlalchemy.ext.asyncio import AsyncSession

from crud.accounts.users import get_user_by_id
from crud.model.catalog import get_model_and_version
from crud.binary_change import tasks as task_crud
from crud.personal_tasks.attempts import find_task_for_result
from models.binary_change_results import BinaryChangeResult
from models.inference_jobs import InferenceJob
from schemas.model.manifest import ModelManifest
from services.binary_change.errors import BinaryTaskError
from services.image.errors import WorkflowConflictError, WorkflowInputError, WorkflowNotFoundError
from services.image.inputs import lock_inputs, prepare_inputs
from services.inference.errors import inference_failure_message
from services.inference.progress import get_wait_reason
from services.model.availability import prepare_version_assets, recheck_version
from services.model.storage import VerifiedModelAssets, get_model_asset_store
from services.personal_tasks.attempts import accept_task


async def resolve_binary_production(db: AsyncSession, model_id: int, assets: VerifiedModelAssets | None) -> dict:
    # Switch, offline and deletion all lock the logical model first.
    model, version = await get_model_and_version(db, model_id, lock=True)
    if model is None:
        raise BinaryTaskError(404, "未找到所选模型，请重新选择检测模型")
    decision = await recheck_version(model, version, "change-detection", get_model_asset_store(), assets)
    rejection = decision.rejection_for("new_task")
    if rejection is not None:
        status = 422 if rejection.code == "MODEL_VERSION_INCOMPATIBLE" else 409
        raise BinaryTaskError(status, rejection.message, error_code=rejection.code)
    assert version is not None
    manifest = ModelManifest.model_validate(version.manifest)
    return {
        "id": model.id,
        "name": model.model_name,
        "version_id": version.id,
        "version": version.version,
        "threshold": manifest.threshold,
        "package_sha256": version.package_sha256,
        "weight_sha256": version.weight_sha256,
        "code_config_sha256": version.code_config_sha256,
        "image_digest": version.image_digest,
    }


async def get_task(db: AsyncSession, user_id: int, task_id: str) -> tuple[BinaryChangeResult, InferenceJob]:
    task = await task_crud.get_for_owner(db, user_id, task_id)
    if task is None:
        raise BinaryTaskError(404, "暂未找到这次二值检测任务，请稍后到“变化历史”核对，先不要重复提交")
    return task


async def serialize_task_progress(db: AsyncSession, row: BinaryChangeResult, job: InferenceJob) -> dict:
    data = serialize_task(row, job)
    reason = await get_wait_reason(db, job)
    if reason is not None:
        data["wait_reason"] = reason
    return data


def serialize_task(row: BinaryChangeResult, job: InferenceJob) -> dict:
    sources = [{key: source[key] for key in ("id", "name", "capture_date")} for source in row.inputs]
    failure = None
    if job.failure is not None:
        code = job.failure["code"]
        failure = {"code": code, "message": inference_failure_message(code, binary=True)}
    return {
        "task_id": row.id,
        "status": job.status,
        "source": {
            "before": sources[0],
            "after": sources[1],
            "model": {key: row.model[key] for key in ("id", "name", "version_id", "version", "threshold")},
        },
        "failure": failure,
        "cleanup_pending": job.cleanup_pending,
        "started_at": job.started_at,
        "finished_at": job.finished_at,
    }


async def list_history(db: AsyncSession, user_id: int, page: int, page_size: int) -> dict:
    tasks, total = await task_crud.list_succeeded(db, user_id, offset=(page - 1) * page_size, limit=page_size)
    return {
        "items": [serialize_task(row, job) for row, job in tasks], "total": total, "page": page, "pageSize": page_size,
    }


async def submit_binary_task(
    db: AsyncSession, *, user_id: int, before_image_id: int, after_image_id: int, model_id: int,
) -> tuple[BinaryChangeResult, InferenceJob]:
    if before_image_id == after_image_id:
        raise BinaryTaskError(422, "请选择两条不同的影像记录")
    try:
        prepared = await prepare_inputs(db, user_id, (before_image_id, after_image_id), include_mask=True)
        catalog_model, version = await get_model_and_version(db, model_id)
        model_assets = await prepare_version_assets(db, catalog_model, version, "change-detection")
        if await get_user_by_id(db, user_id, lock=True) is None:
            raise BinaryTaskError(404, "未找到当前账号，请重新登录")
        images = await lock_inputs(db, user_id, prepared)
    except WorkflowNotFoundError as exc:
        raise BinaryTaskError(404, str(exc)) from exc
    except WorkflowInputError as exc:
        raise BinaryTaskError(422, str(exc)) from exc
    except WorkflowConflictError as exc:
        raise BinaryTaskError(409, str(exc), **exc.data) from exc

    inputs = [
        {
            "id": source.image_id,
            "name": image.image_name,
            "capture_date": image.capture_date.isoformat() if image.capture_date is not None else None,
            "path": str(source.path),
            "sha256": source.sha256,
            "mask_sha256": source.mask_sha256,
        }
        for image, source in zip(images, prepared, strict=True)
    ]
    model = await resolve_binary_production(db, model_id, model_assets)
    identity = sha256(json.dumps([
        *((source["id"], source["sha256"], source["mask_sha256"]) for source in inputs),
        model["version_id"], model["threshold"],
    ], separators=(",", ":")).encode()).hexdigest()
    task = await task_crud.lock_task_by_identity(db, user_id, identity)
    if task is not None:
        row, job = task
        if job.can_retry:
            personal_task = await find_task_for_result(db, user_id, "binary_change", row.id)
            await accept_task(db, user_id=user_id, kind="binary_change", business_id=row.id,
                              inference_job_id=job.id, task=personal_task)
            task_crud.requeue_task(row, job, inputs, model["version_id"])
    else:
        task = task_crud.add_task(db, user_id, identity, inputs, model)
        row, job = task
        await accept_task(db, user_id=user_id, kind="binary_change", business_id=row.id, inference_job_id=job.id)
    await db.commit()
    return task
