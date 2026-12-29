from typing import Literal

from sqlalchemy.ext.asyncio import AsyncSession

from crud.administrative_division.catalog import find_division, search_divisions
from crud.image.suggestions import list_preferences
from models.administrative_divisions import AdministrativeDivision
from schemas.image.contracts import ImageSuggestion, ImageSuggestionField
from schemas.image.resolution import ImageFieldError


# Spec 03 examples and the existing high-resolution imagery fixtures.
_BUILTINS = {"satellite": ("高分一号", "高分二号"), "imageType": ("多光谱",)}
_SUGGESTION_LIMIT = 20


def _division_suggestion(division: AdministrativeDivision, source: Literal["personal", "division"]) -> ImageSuggestion:
    return ImageSuggestion(
        value=division.code, label=division.full_name, source=source, version=division.version,
        provider=division.provider, updated_at=division.updated_at,
    )


async def search(db: AsyncSession, user_id: int, field: ImageSuggestionField, query: str) -> list[ImageSuggestion]:
    query = query.strip()
    preferences = await list_preferences(db, user_id, field, query, _SUGGESTION_LIMIT)
    personal = [
        _division_suggestion(division, "personal") if division else
        ImageSuggestion(value=value, label=value, source="personal")
        for value, division in preferences
    ]
    if field == "regionCode":
        public = [_division_suggestion(item, "division") for item in await search_divisions(db, query, _SUGGESTION_LIMIT)]
    else:
        public = [
            ImageSuggestion(value=value, label=value, source="builtin")
            for value in _BUILTINS[field] if query.casefold() in value.casefold()
        ]
    personal_keys = {(item.value, item.version) for item in personal}
    return personal + [item for item in public if (item.value, item.version) not in personal_keys]


async def resolve_region_name(db: AsyncSession, code: str | None, version: str | None) -> str | None:
    if not version:
        return None
    if not code:
        raise ImageFieldError("regionCode", "请选择区域代码，或清空后重新填写")
    division = await find_division(db, code, version)
    if division is None:
        raise ImageFieldError("regionCode", "无法核对所选行政区划，请重新搜索并选择")
    return division.full_name
