"""Search official divisions and import complete versions of the catalog."""

from collections.abc import Sequence

from sqlalchemy import case, func, insert, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from sqlalchemy.sql.selectable import ScalarSelect

from models.administrative_divisions import AdministrativeDivision


def current_division_version() -> ScalarSelect[str]:
    return select(func.max(AdministrativeDivision.version)).correlate(None).scalar_subquery()


async def search_divisions(
    session: AsyncSession, query: str, limit: int = 20,
) -> list[AdministrativeDivision]:
    division = AdministrativeDivision
    statement = select(division).where(division.version == current_division_version())
    terms = query.split()
    if not terms:
        provinces = statement.where(division.level == 1).order_by(division.code)
        return list((await session.scalars(provinces)).all())

    for term in terms:
        statement = statement.where(or_(
            division.code.contains(term, autoescape=True),
            division.full_name.contains(term, autoescape=True),
        ))
    keyword = "".join(terms)
    statement = statement.order_by(
        case(
            (division.code == keyword, 0),
            (division.name == keyword, 1),
            (division.full_name == keyword, 2),
            (division.code.startswith(keyword, autoescape=True), 3),
            (division.name.startswith(keyword, autoescape=True), 4),
            (division.name.contains(keyword, autoescape=True), 5),
            else_=6,
        ),
        division.code,
    )
    return list((await session.scalars(statement.limit(limit))).all())


async def find_division(
    session: AsyncSession, code: str, version: str | None = None,
) -> AdministrativeDivision | None:
    return await session.scalar(select(AdministrativeDivision).where(
        AdministrativeDivision.code == code,
        AdministrativeDivision.version == (version if version is not None else current_division_version()),
    ))


async def division_count(session: AsyncSession, version: str) -> int:
    statement = select(func.count()).select_from(AdministrativeDivision).where(
        AdministrativeDivision.version == version,
    )
    return (await session.execute(statement)).scalar_one()


async def publish_divisions(
    session: AsyncSession, version: str, divisions: Sequence[AdministrativeDivision],
) -> None:
    table = AdministrativeDivision.__table__
    # Each version is immutable. Serialize importers while search keeps reading the last committed release.
    await session.execute(text("LOCK TABLE administrative_divisions IN SHARE ROW EXCLUSIVE MODE"))
    published = {
        row["code"]: dict(row)
        for row in (await session.execute(select(table).where(table.c.version == version))).mappings()
    }
    records = {
        division.code: {column.name: getattr(division, column.name) for column in table.columns}
        for division in divisions
    }
    if published:
        if published != records:
            raise ValueError(f"行政区划版本 {version} 已存在且内容不同，请导入新版本")
        return

    await session.execute(insert(table), list(records.values()))
