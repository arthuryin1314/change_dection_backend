"""Model catalog, immutable version and production lifecycle rules."""
import asyncio
import logging
import re
from collections.abc import Sequence
from typing import BinaryIO

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from crud.model import builds, catalog
from models.system_models import SystemModel, SystemModelVersion
from schemas.model.contracts import MLModelUpdateRequest, describe_model_input
from services.model.packages import ModelPackage, parse_model_package
from services.model.storage import ModelAssetStore


MODEL_NOT_FOUND_MESSAGE = "未找到该模型，请刷新模型仓库后核对"
VERSION_NOT_FOUND_MESSAGE = "未找到该版本，请点“刷新状态”核对版本列表"
_DUPLICATE_VERSION_MESSAGE = "版本号已存在，请将 manifest.yml 的 version 改为新版本号后重新打包上传"


class ModelNotFound(LookupError):
    pass


class ModelConflict(ValueError):
    pass


class ModelTypeMismatch(ValueError):
    pass


class ModelDeletionBlocked(Exception):
    def __init__(self, message: str, versions: list[dict]):
        super().__init__(message)
        self.versions = versions


async def update_model_metadata(db: AsyncSession, model_id: int, metadata: MLModelUpdateRequest) -> None:
    if not await catalog.update_model_metadata(db, model_id, metadata):
        raise ModelNotFound(MODEL_NOT_FOUND_MESSAGE)
    await db.commit()


async def _check_model_deletion(db: AsyncSession, versions: Sequence[SystemModelVersion], viewer_id: int) -> None:
    version_ids = [version.id for version in versions]
    processing = {version.id for version in versions if version.status in ("UPLOADING", "BUILDING", "VALIDATING")}
    unfinished = await builds.count_unfinished_attempts(db, version_ids)
    references = await catalog.list_model_version_references(db, version_ids, viewer_id)
    if processing:
        message = "系统还在准备或检查模型版本，暂时不能删除模型。请等处理完毕后再试。"
    elif unfinished:
        message = "系统还要清理相关任务的临时文件，暂时不能删除模型。请稍后再试。"
    elif references:
        message = "已有任务或历史结果仍在使用这个模型，暂时不能删除。请先查看关联记录。"
    else:
        return

    accounts_by_version: dict[int, dict[str, dict]] = {}
    for version_id, scope, record_type, status, count in references:
        by_scope = accounts_by_version.setdefault(version_id, {})
        account = by_scope.setdefault(scope, {"scope": scope, "records": []})
        record = {"record_type": record_type, "count": count}
        if status is not None:
            record["status"] = status
        account["records"].append(record)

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
        model = await catalog.lock_system_model(db, model_id)
        if model is None:
            raise ModelNotFound("未找到该模型，可能已删除。请先刷新模型仓库核对，避免重复删除")
        versions = await catalog.list_model_versions(db, model_id, lock=True)
        await _check_model_deletion(db, versions, viewer_id)
        version_ids = [version.id for version in versions]
        storage_keys = [version.storage_key for version in versions if version.storage_key is not None]
        await catalog.delete_catalog_entry(db, model, version_ids)
        await db.commit()
    except IntegrityError as exc:
        await db.rollback()
        if getattr(exc.orig, "sqlstate", None) == "23503":
            raise ModelConflict("仍有记录需要这个模型，暂时不能删除。请刷新模型仓库后再试。") from exc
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


async def receive_uploaded_model(
    db: AsyncSession, source: BinaryIO, store: ModelAssetStore, *,
    model_id: int | None, metadata: MLModelUpdateRequest | None,
) -> SystemModelVersion:
    package = await asyncio.to_thread(parse_model_package, source)
    try:
        return await receive_model_version(db, package, store, model_id=model_id, metadata=metadata)
    finally:
        await asyncio.to_thread(package.close)


async def receive_model_version(
    db: AsyncSession, package: ModelPackage, store: ModelAssetStore, *,
    model_id: int | None, metadata: MLModelUpdateRequest | None,
) -> SystemModelVersion:
    storage_key = None
    committed = False
    commit_started = False
    model: SystemModel | None
    try:
        if model_id is None:
            if metadata is None:
                raise ValueError("新模型需要目录信息")
            model = SystemModel(**metadata.model_dump(), model_type=package.manifest.model_type)
            await catalog.create_system_model(db, model)
        else:
            model = await catalog.lock_system_model(db, model_id)
            if model is None:
                raise ModelNotFound("未找到要追加版本的模型，请刷新模型仓库后重新选择")
            if model.model_type != package.manifest.model_type:
                raise ModelTypeMismatch("manifest.yml 中的 model_type 与所选模型不一致，请上传相同类型的模型包")
        if await catalog.has_model_version(db, model.id, package.manifest.version):
            raise ModelConflict(_DUPLICATE_VERSION_MESSAGE)
        manifest = package.manifest
        version = SystemModelVersion(
            model_id=model.id, version=manifest.version, status="UPLOADING",
            framework=f"{manifest.framework.name} {manifest.framework.version}",
            input_description=describe_model_input(len(manifest.input_bands), paired=manifest.inputs == 2),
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
        await catalog.create_system_model_version(db, version)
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
            raise ModelConflict(_DUPLICATE_VERSION_MESSAGE) from exc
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
    records = await catalog.lock_version_for_publication(db, version_id)
    if records is None:
        raise ValueError("模型版本不存在")
    model, version = records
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


async def retry_model_validation(db: AsyncSession, model_id: int, version_id: int) -> str:
    version = await catalog.get_model_version(db, model_id, version_id, lock=True)
    if version is None:
        raise ModelNotFound(VERSION_NOT_FOUND_MESSAGE)
    if version.status not in ("BUILD_FAILED", "VALIDATION_FAILED") or version.package_sha256 is None:
        raise ModelConflict("只有运行环境准备失败或验证失败的版本才能重新验证。请先点“刷新状态”核对。")
    if await builds.has_unfinished_attempt(db, version_id):
        raise ModelConflict("上次验证的临时文件或运行环境尚未清理，无法重新验证。请联系开发人员。")
    version.status = "UPLOADING"
    await db.commit()
    return version.status


async def _lock_model_version(
    db: AsyncSession, model_id: int, version_id: int,
) -> tuple[SystemModel, SystemModelVersion]:
    # Submission uses the same model-first order, so it resolves an entire version switch.
    model = await catalog.lock_system_model(db, model_id)
    if model is None:
        raise ModelNotFound(MODEL_NOT_FOUND_MESSAGE)
    version = await catalog.get_model_version(db, model_id, version_id, lock=True)
    if version is None:
        raise ModelNotFound(VERSION_NOT_FOUND_MESSAGE)
    return model, version


async def publish_production_version(db: AsyncSession, model_id: int, version_id: int) -> int:
    model, version = await _lock_model_version(db, model_id, version_id)
    if (version.status != "AVAILABLE" or version.image_digest is None
            or version.package_sha256 is None or version.manifest is None or version.storage_key is None):
        raise ModelConflict("该版本还没有通过验证，或所需文件不完整，暂时不能供新任务使用。请查看版本状态。")
    model.production_version_id = version.id
    await db.commit()
    return version.id


async def retire_model_version(db: AsyncSession, model_id: int, version_id: int) -> int | None:
    model, version = await _lock_model_version(db, model_id, version_id)
    if version.status not in ("AVAILABLE", "OFFLINE"):
        raise ModelConflict("只有已验证的可用版本可以下线")
    if model.production_version_id == version.id:
        model.production_version_id = None
    version.status = "OFFLINE"
    await db.commit()
    return model.production_version_id
