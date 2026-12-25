"""Model version decisions shared by the catalog and task admission."""

import asyncio
from dataclasses import dataclass, replace
from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from sqlalchemy.ext.asyncio import AsyncSession

from crud.model import catalog
from models.system_models import SystemModel, SystemModelVersion
from schemas.model.contracts import (
    AdminMLModelListItem, BusinessCapability, MLModelListItem, ModelAvailability, ModelLifecycleAction,
    ModelType, ModelUsageStatus, ModelValidationStatus, ModelVersionSummary, PublicModelVersionSummary,
)
from services.model.storage import (
    InvalidModelAssets, ModelAssetStore, VerifiedModelAssets, check_model_version_assets, get_model_asset_store,
)


VersionAvailability = Literal["CURRENT", "RETAINED", "OFFLINE", "MISSING", "UNAVAILABLE"]
VersionAction = Literal["new_task", "retry_original", "repair_original"]


@dataclass(frozen=True)
class VersionRejection:
    code: str
    message: str


@dataclass(frozen=True)
class VersionDecision:
    status: VersionAvailability
    allowed_actions: tuple[VersionAction, ...] = ()
    reason: VersionRejection | None = None
    verified_assets: VerifiedModelAssets | None = None

    def rejection_for(self, action: VersionAction) -> VersionRejection | None:
        if action in self.allowed_actions:
            return None
        if self.status == "RETAINED":
            return VersionRejection("MODEL_VERSION_NOT_CURRENT", "这个版本已不是当前版本，请重新选择可用模型。")
        return self.reason


def assess_version(
    model: SystemModel | None, version: SystemModelVersion | None, model_type: ModelType,
    *, exact: bool = False, assets_intact: bool = True,
) -> VersionDecision:
    if model is not None and model.model_type != model_type:
        return VersionDecision("UNAVAILABLE", reason=VersionRejection(
            "MODEL_VERSION_INCOMPATIBLE", "这个模型不适用于当前任务，请选择其他可用模型。",
        ))
    if model is not None and not exact and model.production_version_id is None:
        return VersionDecision("MISSING", reason=VersionRejection(
            "MODEL_NO_CURRENT_VERSION", "这个模型暂时没有当前可用版本，请选择其他模型或联系管理员。",
        ))
    if model is None or version is None or version.model_id != model.id:
        return VersionDecision("MISSING", reason=VersionRejection(
            "MODEL_VERSION_NOT_FOUND", "找不到任务使用的模型版本，请核对后选择可用模型。",
        ))
    if version.status == "OFFLINE":
        return VersionDecision("OFFLINE", reason=VersionRejection(
            "MODEL_VERSION_OFFLINE", "原任务使用的模型版本已停用。可联系管理员恢复，或使用可用版本新建任务。",
        ))
    if (version.status != "AVAILABLE" or version.image_digest is None or version.package_sha256 is None
            or version.storage_key is None or version.manifest is None
            or version.manifest.get("model_type") != model_type or not assets_intact):
        return VersionDecision("UNAVAILABLE", reason=VersionRejection(
            "MODEL_VERSION_UNAVAILABLE", "这个模型版本暂时不可用，请选择其他模型或联系管理员。",
        ))
    if model.production_version_id == version.id:
        return VersionDecision("CURRENT", ("new_task", "retry_original", "repair_original"))
    return VersionDecision("RETAINED", ("retry_original", "repair_original"))


async def inspect_version(
    model: SystemModel | None, version: SystemModelVersion | None, model_type: ModelType, store: ModelAssetStore,
    *, exact: bool = False,
) -> VersionDecision:
    decision = assess_version(model, version, model_type, exact=exact)
    if version is not None and decision.allowed_actions:
        try:
            verified = await asyncio.to_thread(check_model_version_assets, version, store)
        except InvalidModelAssets:
            return assess_version(model, version, model_type, exact=exact, assets_intact=False)
        return replace(decision, verified_assets=verified)
    return decision


async def prepare_version_assets(
    db: AsyncSession, model: SystemModel | None, version: SystemModelVersion | None, model_type: ModelType,
    *, exact: bool = False,
) -> VerifiedModelAssets | None:
    # Keep the read snapshot and release its database connection before reading large files.
    if model is not None:
        db.expunge(model)
    if version is not None:
        db.expunge(version)
    await db.rollback()
    decision = await inspect_version(model, version, model_type, get_model_asset_store(), exact=exact)
    return decision.verified_assets


async def recheck_version(
    model: SystemModel | None, version: SystemModelVersion | None, model_type: ModelType, store: ModelAssetStore,
    verified: VerifiedModelAssets | None, *, exact: bool = False,
) -> VersionDecision:
    decision = assess_version(model, version, model_type, exact=exact)
    if version is not None and decision.allowed_actions:
        if verified is None or not await asyncio.to_thread(verified.matches, version, store):
            return assess_version(model, version, model_type, exact=exact, assets_intact=False)
    return decision


async def summarize_version(
    model: SystemModel, version: SystemModelVersion, store: ModelAssetStore, *, can_manage: bool,
) -> PublicModelVersionSummary | ModelVersionSummary:
    availability: ModelAvailability = "UNAVAILABLE"
    if model.production_version_id == version.id:
        decision = await inspect_version(model, version, model.model_type, store)
        if "new_task" in decision.allowed_actions:
            availability = "AVAILABLE"
    public = PublicModelVersionSummary.model_validate({
        "id": version.id, "version": version.version, "status": version.status,
        "input_description": version.input_description, "input_bands": version.input_bands,
        "resource_requirements": version.resource_requirements, "availability": availability,
    })
    if not can_manage:
        return public

    usage: ModelUsageStatus = "INACTIVE"
    validation: ModelValidationStatus = "PENDING"
    actions: list[ModelLifecycleAction] = []
    if version.status == "OFFLINE":
        usage, validation, actions = "OFFLINE", "PASSED", ["restore"]
    elif version.status == "AVAILABLE":
        validation = "PASSED"
        if model.production_version_id == version.id:
            usage, actions = "CURRENT", ["offline"]
        else:
            actions = ["set_current", "offline"]
    elif version.status in ("BUILD_FAILED", "VALIDATION_FAILED"):
        validation = "FAILED"

    return ModelVersionSummary(
        **public.model_dump(), framework=version.framework,
        validation_status=validation, usage_status=usage, allowed_actions=actions,
    )


async def summarize_model(
    model: SystemModel, version: SystemModelVersion | None, capability: BusinessCapability | None,
    store: ModelAssetStore, *, can_manage: bool,
) -> MLModelListItem:
    summary = await summarize_version(model, version, store, can_manage=can_manage) if version is not None else None
    availability: ModelAvailability = summary.availability if summary is not None else "UNAVAILABLE"
    fields = {
        "id": model.id, "model_name": model.model_name, "model_type": model.model_type,
        "description": model.description, "tags": model.tags, "production_version_id": model.production_version_id,
        "version": summary, "availability": availability,
        "business_capabilities": [capability] if availability == "AVAILABLE" and capability is not None else [],
    }
    if can_manage:
        return AdminMLModelListItem.model_validate({**fields, "updated_at": model.updated_at})
    return MLModelListItem.model_validate(fields)


async def catalog_page(
    db: AsyncSession, store: ModelAssetStore, *, page: int, page_size: int,
    keyword: str, model_type: ModelType | None, business: BusinessCapability | None, can_manage: bool,
) -> tuple[list[MLModelListItem], int]:
    rows, total = await catalog.list_system_models(
        db, page=page, page_size=page_size, keyword=keyword, model_type=model_type, business=business,
        include_latest=can_manage,
    )
    items = [await summarize_model(model, version, capability, store, can_manage=can_manage)
             for model, version, capability in rows]
    if business is None:
        return items, total
    eligible = [item for item in items if business in item.business_capabilities]
    offset = (page - 1) * page_size
    return eligible[offset:offset + page_size], len(eligible)
