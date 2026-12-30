"""Public original and current model versions for business task details."""

from sqlalchemy.ext.asyncio import AsyncSession

from crud.model import catalog
from models.system_models import SystemModel, SystemModelVersion
from schemas.model.contracts import ModelType
from services.model.availability import VersionDecision, inspect_version
from services.model.storage import get_model_asset_store


def public_model_snapshot(reference: dict, status: str) -> dict:
    return {
        "id": None if status == "LEGACY_UNVERIFIED" else reference.get("id"),
        "name": reference.get("name"), "version": reference.get("version"),
        "version_id": None if status == "LEGACY_UNVERIFIED" else reference.get("version_id"),
        "status": status,
    }


def model_version_pair(reference: dict) -> tuple[int, int] | None:
    model_id, version_id = reference.get("id"), reference.get("version_id")
    if type(model_id) is int and type(version_id) is int:
        return model_id, version_id
    return None


async def inspect_saved_versions(
    db: AsyncSession, pairs: set[tuple[int, int]], model_type: ModelType,
) -> tuple[dict[int, SystemModel], dict[int, SystemModelVersion], dict[tuple[int, int], VersionDecision]]:
    models, versions = await catalog.get_models_and_versions(db, pairs)
    store = get_model_asset_store()
    decisions = {
        (model_id, version_id): await inspect_version(models.get(model_id), versions.get(version_id), model_type, store, exact=True)
        for model_id, version_id in pairs
    }
    return models, versions, decisions


async def task_model_versions(
    db: AsyncSession, reference: dict, model_type: ModelType,
) -> tuple[dict, dict | None, VersionDecision | None]:
    pair = model_version_pair(reference)
    if pair is None:
        return public_model_snapshot(reference, "LEGACY_UNVERIFIED"), None, None
    model_id, version_id = pair
    model, version = await catalog.get_model_and_version(db, model_id, version_id=version_id)
    store = get_model_asset_store()
    original = await inspect_version(model, version, model_type, store, exact=True)
    current = None
    if model is not None and model.production_version_id is not None:
        if model.production_version_id == version_id:
            current_version, decision = version, original
        else:
            current_version = await catalog.get_version(db, model.production_version_id)
            decision = await inspect_version(model, current_version, model_type, store)
        if current_version is not None:
            current = public_model_snapshot({
                "id": model.id, "name": model.model_name, "version_id": current_version.id, "version": current_version.version,
            }, decision.status)
    return public_model_snapshot(reference, original.status), current, original
