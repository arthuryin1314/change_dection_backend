"""Public version status for saved classification comparisons."""

from sqlalchemy.ext.asyncio import AsyncSession

from crud.model import catalog
from services.model.availability import VersionDecision, inspect_version
from services.model.storage import get_model_asset_store


def comparison_model(reference: dict, status: str) -> dict:
    return {
        "id": None if status == "LEGACY_UNVERIFIED" else reference.get("id"),
        "name": reference.get("name"), "version": reference.get("version"),
        "version_id": None if status == "LEGACY_UNVERIFIED" else reference.get("version_id"),
        "status": status,
    }


def _version_pair(reference: dict) -> tuple[int, int] | None:
    model_id, version_id = reference.get("id"), reference.get("version_id")
    if type(model_id) is int and type(version_id) is int:
        return model_id, version_id
    return None


async def comparison_versions(db: AsyncSession, references: list[dict]) -> list[dict]:
    pairs = [_version_pair(reference) for reference in references]
    registered = {pair for pair in pairs if pair is not None}
    models, versions = await catalog.get_models_and_versions(db, registered)
    store = get_model_asset_store()
    decisions = {
        (model_id, version_id): await inspect_version(models.get(model_id), versions.get(version_id), "land-cover", store, exact=True)
        for model_id, version_id in registered
    }
    return [
        comparison_model(reference, "LEGACY_UNVERIFIED" if pair is None else decisions[pair].status)
        for reference, pair in zip(references, pairs, strict=True)
    ]


async def failed_comparison_versions(db: AsyncSession, reference: dict) -> tuple[dict, dict | None, VersionDecision | None]:
    pair = _version_pair(reference)
    if pair is None:
        return comparison_model(reference, "LEGACY_UNVERIFIED"), None, None
    model_id, version_id = pair
    model, version = await catalog.get_model_and_version(db, model_id, version_id=version_id)
    store = get_model_asset_store()
    original = await inspect_version(model, version, "land-cover", store, exact=True)
    current = None
    if model is not None and model.production_version_id is not None:
        if model.production_version_id == version_id:
            current_version, decision = version, original
        else:
            current_version = await catalog.get_version(db, model.production_version_id)
            decision = await inspect_version(model, current_version, "land-cover", store)
        if current_version is not None:
            current = comparison_model({
                "id": model.id, "name": model.model_name, "version_id": current_version.id, "version": current_version.version,
            }, decision.status)
    return comparison_model(reference, original.status), current, original
