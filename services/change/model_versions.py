"""Public version status for saved classification comparisons."""

from sqlalchemy.ext.asyncio import AsyncSession

from services.model.task_versions import inspect_saved_versions, model_version_pair, public_model_snapshot


async def comparison_versions(db: AsyncSession, references: list[dict]) -> list[dict]:
    pairs = [model_version_pair(reference) for reference in references]
    registered = {pair for pair in pairs if pair is not None}
    _, _, decisions = await inspect_saved_versions(db, registered, "land-cover")
    return [
        public_model_snapshot(reference, "LEGACY_UNVERIFIED" if pair is None else decisions[pair].status)
        for reference, pair in zip(references, pairs, strict=True)
    ]
