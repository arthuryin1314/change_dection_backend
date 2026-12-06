"""Submit a durable binary change task pinned to an immutable model version."""
import asyncio
from hashlib import sha256
import json
from pathlib import Path
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from crud import images
from models.binary_change_results import BinaryArtifactMetadata, BinaryChangeResult
from models.inference_jobs import InferenceJob
from models.system_models import SystemModel, SystemModelVersion
from models.users import User
from router.image import image_lifecycle
from schemas.model_manifest import ModelManifest
from services.binary_artifacts import binary_storage_root, is_binary_artifact_reusable
from utils.content_hash import resolve_content_sha256


def _image_snapshot(image) -> dict:
    if image.img_path is None:
        raise HTTPException(422, "影像源文件不存在或不可访问")
    path = Path(image.img_path).resolve()
    mask = path.with_name(path.name + ".msk")
    try:
        content = resolve_content_sha256(path)
        mask_sha256 = resolve_content_sha256(mask).sha256 if mask.is_file() else None
    except OSError as exc:
        raise HTTPException(422, "影像源文件不存在或不可访问") from exc
    return {
        "id": image.id,
        "name": image.image_name,
        "capture_date": image.capture_date.isoformat() if image.capture_date is not None else None,
        "path": str(path),
        "sha256": content.sha256,
        "mask_sha256": mask_sha256,
    }


async def resolve_binary_production(db: AsyncSession, model_id: int) -> dict:
    # Switch, offline and deletion all lock the logical model first.
    model = await db.scalar(select(SystemModel).where(SystemModel.id == model_id).with_for_update())
    if model is None:
        raise HTTPException(404, "模型不存在")
    version = (
        await db.get(SystemModelVersion, model.production_version_id)
        if model.production_version_id is not None
        else None
    )
    unavailable = "该模型没有可调用的二值变化检测生产版本"
    if (
        model.model_type != "change-detection"
        or version is None
        or version.status != "AVAILABLE"
        or version.image_digest is None
        or version.package_sha256 is None
        or version.storage_key is None
        or version.manifest is None
    ):
        raise HTTPException(422, unavailable)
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


async def get_reusable_artifact(row: BinaryChangeResult) -> BinaryArtifactMetadata | None:
    artifact = row.artifact
    if artifact is not None and await asyncio.to_thread(
        is_binary_artifact_reusable, binary_storage_root(), row.id, artifact,
    ):
        return artifact
    return None


async def has_unfinished_binary_tasks(db: AsyncSession, user_id: int) -> bool:
    task_id = await db.scalar(select(InferenceJob.id).join(
        BinaryChangeResult, BinaryChangeResult.id == InferenceJob.binary_result_id,
    ).where(
        BinaryChangeResult.user_id == user_id, InferenceJob.finished_at.is_(None),
    ).limit(1))
    return task_id is not None


async def binary_result_ids_for_owner(db: AsyncSession, user_id: int) -> tuple[str, ...]:
    return tuple(await db.scalars(select(BinaryChangeResult.id).where(BinaryChangeResult.user_id == user_id)))


async def submit_binary_task(
    db: AsyncSession, *, user_id: int, before_image_id: int, after_image_id: int, model_id: int,
) -> tuple[BinaryChangeResult, InferenceJob]:
    if before_image_id == after_image_id:
        raise HTTPException(422, "请选择两条不同的影像记录")
    inputs = []
    for image_id in (before_image_id, after_image_id):
        image = await images.get_image_by_id(db, image_id, user_id)
        if image is None:
            raise HTTPException(404, "影像不存在")
        inputs.append(await asyncio.to_thread(_image_snapshot, image))

    # Account closure takes an exclusive lock before checking unfinished jobs.
    owner_id = await db.scalar(select(User.id).where(User.id == user_id).with_for_update(read=True, key_share=True))
    if owner_id is None:
        raise HTTPException(404, "用户不存在")
    model = await resolve_binary_production(db, model_id)
    identity = sha256(json.dumps([
        *((source["id"], source["sha256"], source["mask_sha256"]) for source in inputs),
        model["version_id"], model["threshold"],
    ], separators=(",", ":")).encode()).hexdigest()
    row = await db.scalar(select(BinaryChangeResult).where(
        BinaryChangeResult.user_id == user_id, BinaryChangeResult.identity_sha256 == identity,
    ).with_for_update())
    cleanup_operation = None
    if row is not None:
        job = (await db.execute(select(InferenceJob).where(InferenceJob.binary_result_id == row.id))).scalar_one()
        if job.status == "SUCCEEDED" and await get_reusable_artifact(row) is None:
            # A preview and any delayed cleanup still refer to the old result ID.
            cleanup_operation = image_lifecycle.prepare_binary_history_cleanup(user_id, (row.id,))
            await db.delete(row)
            await db.flush()
            row = None

    if row is None:
        row = BinaryChangeResult(id=uuid4().hex, user_id=user_id, identity_sha256=identity, inputs=inputs, model=model)
        job = InferenceJob(
            id=uuid4().hex, binary_result_id=row.id, version_id=model["version_id"],
            image_path=inputs[0]["path"], status="QUEUED",
        )
        db.add(row)
        db.add(job)
    elif job.status in ("FAILED", "TIMEOUT") and job.finished_at is not None:
        row.inputs, row.artifact = inputs, None
        job.image_path, job.version_id = inputs[0]["path"], model["version_id"]
        job.status, job.failure, job.started_at, job.finished_at = "QUEUED", None, None, None
        job.container_name, job.worker_id, job.gpu_devices = None, None, []
    await db.commit()
    if cleanup_operation is not None:
        await image_lifecycle.finish_binary_history_cleanup(cleanup_operation)
    return row, job
