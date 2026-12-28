from sqlalchemy import Column, Integer, MetaData, Table, Text, String, text


CREATE_LEGACY_ATTACHMENTS = """
    CREATE TABLE boundary_files (
        id SERIAL PRIMARY KEY,
        image_id INTEGER NOT NULL REFERENCES images(id),
        file_prefix VARCHAR(255),
        shp_path TEXT,
        dbf_path TEXT,
        prj_path TEXT
    )
"""

legacy_attachments = Table(
    "boundary_files", MetaData(),
    Column("id", Integer, primary_key=True),
    Column("image_id", Integer, nullable=False),
    Column("file_prefix", String(255)),
    Column("shp_path", Text),
    Column("dbf_path", Text),
    Column("prj_path", Text),
)


async def add_legacy_attachment(db, image_id, **fields):
    result = await db.execute(
        legacy_attachments.insert().values(image_id=image_id, **fields).returning(legacy_attachments),
    )
    return result.one()


async def legacy_attachments_for(db, image_id):
    result = await db.execute(legacy_attachments.select().where(legacy_attachments.c.image_id == image_id))
    return result.all()


async def create_legacy_attachments(sessions):
    async with sessions.begin() as db:
        await db.execute(text(CREATE_LEGACY_ATTACHMENTS))
