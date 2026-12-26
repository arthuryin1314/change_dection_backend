import os
from sqlalchemy.ext.asyncio import create_async_engine, AsyncSession, async_sessionmaker

from config.environment import env_int


database_url = os.environ.get('DATABASE_URL')
if not database_url:
    raise RuntimeError("DATABASE_URL environment variable is required")
DB_POOL_SIZE = env_int("DB_POOL_SIZE", 10, minimum=1)
async_engine = create_async_engine(
    database_url,
    echo=os.environ.get("SQL_ECHO", "false").lower() == "true",
    pool_size=DB_POOL_SIZE,
    max_overflow=env_int("DB_MAX_OVERFLOW", 20, minimum=0),
    pool_pre_ping=True,
)
AsyncSessionLocal = async_sessionmaker(
    bind=async_engine,
    expire_on_commit=False,
    class_=AsyncSession
)
async def get_db():
    async with AsyncSessionLocal() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise
