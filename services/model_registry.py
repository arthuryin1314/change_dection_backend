"""Receive immutable versions and accept trusted build-worker validation results."""
import asyncio
import logging
import re
from collections.abc import Sequence

from fastapi import HTTPException
from sqlalchemy import delete, func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from crud.system_models import list_model_version_references
from models.system_models import ModelBuildAttempt, SystemModel, SystemModelVersion
from schemas.ml_models import MLModelUpdateRequest
from services.model_packages import ModelPackage
from utils.model_asset_storage import ModelAssetStore


class ModelDeletionBlocked(Exception):
    def __init__(self, message: str, versions: list[dict]):
        super().__init__(message)
        self.versions = versions


async def _check_model_deletion(db: AsyncSession, versions: Sequence[SystemModelVersion], viewer_id: int) -> None:
    version_ids = [version.id for version in versions]
    processing = {version.id for version in versions if version.status in ("UPLOADING", "BUILDING", "VALIDATING")}
    unfinished = dict((await db.execute(select(ModelBuildAttempt.version_id, func.count()).where(
        ModelBuildAttempt.version_id.in_(version_ids), ModelBuildAttempt.finished_at.is_(None),
    ).group_by(ModelBuildAttempt.version_id))).all())
    references = await list_model_version_references(db, version_ids, viewer_id)
    if processing:
        message = "模型仍有待构建、构建中或验证中的版本，请等待处理完成后再删除"
    elif unfinished:
        message = "模型仍有未清理的运行任务，请先恢复 Worker 完成清理"
    elif any(row.pins_version for row in references):
        message = "模型或版本仍被历史结果或其他记录引用，不能删除"
    else:
        return

    accounts_by_version = {}
    for version_id, user_id, username, phone, record_type, _pins_version, count in references:
        accounts = accounts_by_version.setdefault(version_id, {})
        is_self = user_id == viewer_id
        account = accounts.setdefault(user_id, {
            "user_id": user_id, "is_self": is_self,
            "username": None if is_self else username, "phone": None if is_self else phone,
            "records": [],
        })
        account["records"].append({"record_type": record_type, "count": count})

    details = []
    for version in versions:
        system_records = []
        if version.id in processing:
            system_records.append({"record_type": "version_processing", "count": 1})
        elif version.id in unfinished:
            system_records.append({"record_type": "build_cleanup_pending", "count": unfinished[version.id]})
        accounts = list(accounts_by_version.get(version.id, {}).values())
        if accounts or system_records:
            details.append({
                "version_id": version.id, "version": version.version,
                "accounts": accounts, "system_records": system_records,
            })
    raise ModelDeletionBlocked(message, details)


async def delete_registered_model(db: AsyncSession, model_id: int, store: ModelAssetStore, viewer_id: int) -> bool:
    """Delete an idle catalog entry; return whether private asset cleanup remains.

    Lock model then versions, matching upload/publication. Worker claims and
    retries also lock versions, so their status cannot change under this check.
    Files are removed only after a positively acknowledged database commit.
    """
    try:
        model = await db.scalar(select(SystemModel).where(SystemModel.id == model_id).with_for_update())
        if model is None:
            raise HTTPException(404, "模型不存在或已删除")
        versions = (await db.scalars(select(SystemModelVersion).where(
            SystemModelVersion.model_id == model_id,
        ).order_by(SystemModelVersion.id).with_for_update())).all()
        await _check_model_deletion(db, versions, viewer_id)
        version_ids = [version.id for version in versions]
        storage_keys = [version.storage_key for version in versions if version.storage_key is not None]
        model.production_version_id = None
        await db.flush()
        await db.execute(delete(ModelBuildAttempt).where(ModelBuildAttempt.version_id.in_(version_ids)))
        await db.execute(delete(SystemModelVersion).where(SystemModelVersion.model_id == model_id))
        await db.delete(model)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if getattr(exc.orig, "sqlstate", None) == "23503":
            raise HTTPException(409, "模型或版本仍被历史结果或其他记录引用，不能删除") from exc
        raise
    except BaseException:
        await db.rollback()
        raise

    cleanup_pending = False
    for key in storage_keys:
        try:
            await asyncio.to_thread(store.remove, key)
        except Exception:
            # The registry deletion is already durable. Report partial cleanup
            # and retain its opaque key for operations; never report full success.
            cleanup_pending = True
            logging.getLogger(__name__).exception("模型 %s 已删除，资产待清理：%s", model_id, key)
    return cleanup_pending


async def receive_model_version(
    db: AsyncSession, package: ModelPackage, store: ModelAssetStore, *,
    model_id: int | None, metadata: MLModelUpdateRequest | None,
) -> SystemModelVersion:
    storage_key = None
    committed = False
    commit_started = False
    try:
        if model_id is None:
            if metadata is None:
                raise ValueError("新模型需要目录信息")
            model = SystemModel(**metadata.model_dump(), model_type=package.manifest.model_type)
            db.add(model)
            await db.flush()
        else:
            model = (await db.execute(select(SystemModel).where(SystemModel.id == model_id).with_for_update())).scalar_one_or_none()
            if model is None:
                raise HTTPException(404, "模型不存在")
            if model.model_type != package.manifest.model_type:
                raise HTTPException(422, "模型包类型与已有模型不一致")
        duplicate = await db.scalar(select(SystemModelVersion.id).where(
            SystemModelVersion.model_id == model.id, SystemModelVersion.version == package.manifest.version,
        ))
        if duplicate is not None:
            raise HTTPException(409, "该模型版本号已存在，请使用新版本号")
        manifest = package.manifest
        version = SystemModelVersion(
            model_id=model.id, version=manifest.version, status="UPLOADING",
            framework=f"{manifest.framework.name} {manifest.framework.version}",
            input_description=f"{'单幅' if manifest.inputs == 1 else '成对'} GeoTIFF；{len(manifest.input_bands)} 波段",
            input_bands=manifest.input_bands, resource_requirements=manifest.resources.model_dump(),
            code_config_sha256=package.code_config_sha256, weight_sha256=package.weight_sha256,
            package_sha256=package.package_sha256, manifest_sha256=package.manifest_sha256,
            dependency_sha256=package.dependency_sha256, manifest=manifest.model_dump(mode="json"),
            asset_index=[{"path": asset.path, "sha256": asset.sha256, "size": asset.size, "kind": asset.kind} for asset in package.assets],
        )
        # Publish the isolated namespace before the INSERT; a failed transaction
        # removes only its own files. No model code is loaded or run here.
        publish = asyncio.create_task(asyncio.to_thread(store.put, package.assets))
        try:
            storage_key = await asyncio.shield(publish)
        except asyncio.CancelledError:
            # Cancelling an awaiting request cannot stop a filesystem thread.
            # Wait for publication before the rollback removes its namespace.
            storage_key = await publish
            raise
        version.storage_key = storage_key
        db.add(version)
        await db.flush()
        commit_started = True
        commit = asyncio.create_task(db.commit())
        try:
            await asyncio.shield(commit)
            committed = True
        except asyncio.CancelledError:
            # A COMMIT already sent to PostgreSQL may succeed after the client
            # disconnects. Keep its published assets when that commit succeeds.
            await commit
            committed = True
            raise
        return version
    except BaseException as exc:
        if not committed:
            await db.rollback()
            # Once COMMIT starts, a lost acknowledgement can look like failure
            # although the row is durable. Retain assets in that uncertain case;
            # an unreferenced namespace is safer than deleting live model data.
            if storage_key is not None and not commit_started:
                await asyncio.to_thread(store.remove, storage_key)
        if isinstance(exc, IntegrityError) and getattr(exc.orig, "sqlstate", None) == "23505":
            raise HTTPException(409, "该模型版本号已存在，请使用新版本号") from exc
        raise


async def complete_model_validation(
    db: AsyncSession, version_id: int, *, expected_package_sha256: str, image_digest: str,
) -> SystemModelVersion:
    """Trusted worker-only Python boundary, deliberately absent from HTTP routes.

    A result is accepted only for the immutable package currently VALIDATING;
    retrying a stale or forged HTTP result cannot publish a version.
    """
    if not re.fullmatch(r"sha256:[a-f0-9]{64}", image_digest):
        raise ValueError("需要有效的运行环境镜像摘要")
    # Lock logical model first in both upload and completion paths.
    model_id = await db.scalar(select(SystemModelVersion.model_id).where(SystemModelVersion.id == version_id))
    if model_id is None:
        raise ValueError("模型版本不存在")
    model = (await db.execute(select(SystemModel).where(SystemModel.id == model_id).with_for_update())).scalar_one()
    version = (await db.execute(select(SystemModelVersion).where(SystemModelVersion.id == version_id).with_for_update())).scalar_one()
    if (version.status != "VALIDATING" or version.package_sha256 is None
            or version.package_sha256 != expected_package_sha256 or version.storage_key is None):
        raise ValueError("只有对应不可变模型包的验证中版本可以接受验证成功结果")
    version.image_digest = image_digest
    version.status = "AVAILABLE"
    if model.production_version_id is None:
        model.production_version_id = version.id
    commit = asyncio.create_task(db.commit())
    try:
        await asyncio.shield(commit)
    except asyncio.CancelledError:
        # Finish an already-sent COMMIT before Worker decides whether to record
        # failure; the durable row may already be AVAILABLE.
        await commit
        raise
    return version
