from dotenv import load_dotenv

load_dotenv()

from contextlib import AsyncExitStack, asynccontextmanager

from fastapi import FastAPI

from config.db_config import DB_POOL_SIZE, async_engine
from config.environment import env_int
from router.accounts.login import ACCOUNTS_PREFIX, login_threads, router
from utils.web.cors import register_cors
from utils.web.exception_handler import register_exception_handlers


@asynccontextmanager
async def lifespan(app: FastAPI):
    prewarm = env_int("LOGIN_DB_PREWARM", 0, minimum=0)
    if prewarm > DB_POOL_SIZE:
        raise ValueError("LOGIN_DB_PREWARM must not exceed DB_POOL_SIZE")
    try:
        # Hold the connections together so each checkout opens a distinct connection.
        async with AsyncExitStack() as connections:
            for _ in range(prewarm):
                await connections.enter_async_context(async_engine.connect())
        async with login_threads(app):
            yield
    finally:
        await async_engine.dispose()


app = FastAPI(lifespan=lifespan, docs_url=None, redoc_url=None, openapi_url=None)
register_cors(app)
app.include_router(router, prefix=ACCOUNTS_PREFIX, tags=['users'])
register_exception_handlers(app)
