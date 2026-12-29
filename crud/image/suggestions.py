from sqlalchemy import and_, func, or_, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.ext.asyncio import AsyncSession

from crud.administrative_division.catalog import current_division_version
from models.administrative_divisions import AdministrativeDivision
from models.images import ImageMetadataPreference
from schemas.image.contracts import ImageSuggestionField


async def list_preferences(
    db: AsyncSession, user_id: int, field: ImageSuggestionField, query: str, limit: int,
) -> list[tuple[str, AdministrativeDivision | None]]:
    preference = ImageMetadataPreference
    division = AdministrativeDivision
    filters = [preference.user_id == user_id, preference.field == field]
    order = (preference.last_used_at.desc(), preference.value)
    if field != "regionCode":
        if query:
            filters.append(preference.value.icontains(query, autoescape=True))
        values = await db.execute(select(preference.value).where(*filters).order_by(*order).limit(limit))
        return [(value, None) for (value,) in values]

    filters.append(or_(~preference.is_division, division.code.is_not(None)))
    for term in query.split():
        filters.append(or_(preference.value.icontains(term, autoescape=True),
                           division.full_name.icontains(term, autoescape=True)))
    statement = (
        select(preference.value, division)
        .outerjoin(division, and_(
            preference.is_division, division.code == preference.value,
            division.version == current_division_version(),
        ))
        .where(*filters)
        .order_by(*order)
        .limit(limit)
    )
    return [(value, matched) for value, matched in await db.execute(statement)]


async def remember_preferences(
    db: AsyncSession, user_id: int, satellite: str | None, image_type: str | None, region_code: str | None,
    *, official_region: bool,
) -> None:
    rows = [
        {"user_id": user_id, "field": field, "value": value, "is_division": field == "regionCode" and official_region}
        for field, value in (("satellite", satellite), ("imageType", image_type), ("regionCode", region_code)) if value
    ]
    if rows:
        statement = insert(ImageMetadataPreference).values(rows)
        await db.execute(statement.on_conflict_do_update(
            index_elements=["user_id", "field", "value", "is_division"],
            set_={"last_used_at": func.now()},
        ))
