from dotenv import load_dotenv
load_dotenv()

from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from httpx import AsyncClient
from config.db_config import AsyncSessionLocal, async_engine
from models.Base import Base
from models import ml_models as ml_model_metadata
from models import classification_results as classification_result_metadata
from models import change_results as change_result_metadata
from models import inference_jobs as inference_job_metadata
from models import sms_verification as sms_verification_metadata  # noqa: E402, F401
from router.accounts import routes as accounts
from utils.web.exception_handler import register_exception_handlers
from router.image import routes as images
from router.history import routes as history
from services.resource import recovery
from services.image import upload_sessions
from router.identification import segment
from router import ml_models
from router.identification import results as identification_results
from router.change import routes as change_results
from router.binary_change import routes as binary_change_tasks
from crud.change import results as change_result_crud
from services.identification.lifecycle import recover_expired_processing_results
from services.sms.verification import SmsVerificationService
from services.change.orchestration import (
    start_stale_scan,
    stop_change_orchestration,
)
from datetime import datetime, timezone


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)

    await recover_expired_processing_results(
        AsyncSessionLocal,
        now=datetime.now(timezone.utc),
    )
    async with AsyncSessionLocal() as db:
        await change_result_crud.expire_stale(db, now=datetime.now(timezone.utc))
        await db.commit()
    await recovery.recover_cleanup_operations(AsyncSessionLocal)
    async with AsyncClient() as sms_http:
        app.state.sms_verification = SmsVerificationService(AsyncSessionLocal, sms_http)
        upload_sessions.start_tmp_cleanup_task()
        recovery.start_cleanup_task(AsyncSessionLocal)
        start_stale_scan()
        try:
            yield
        finally:
            await stop_change_orchestration()
            await recovery.stop_cleanup_task()
            await upload_sessions.stop_tmp_cleanup_task()


origins = ['http://localhost:5173']
app = FastAPI(lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=origins,
    allow_methods=["*"],
    allow_headers=["*"],
    allow_credentials=True,
)
app.include_router(accounts.router)
app.include_router(images.router)
app.include_router(segment.router)
app.include_router(ml_models.router)
app.include_router(identification_results.router)
app.include_router(change_results.router)
app.include_router(binary_change_tasks.router)
app.include_router(history.router)
register_exception_handlers(app)
