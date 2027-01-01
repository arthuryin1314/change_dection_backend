from dotenv import load_dotenv
load_dotenv()

import asyncio
from contextlib import asynccontextmanager, suppress

from fastapi import FastAPI
from httpx import AsyncClient, Timeout
from config.db_config import AsyncSessionLocal, async_engine
from models.Base import Base
from models import classification_results as classification_result_metadata
from models import change_results as change_result_metadata
from models import inference_jobs as inference_job_metadata
from models import sms_verification as sms_verification_metadata  # noqa: E402, F401
from router.accounts.login import login_threads
from router.accounts import routes as accounts
from utils.web.cors import register_cors
from utils.web.exception_handler import register_exception_handlers
from router.image import routes as images
from router.history import routes as history
from services.administrative_division.catalog import initialize_divisions
from services.resource import recovery
from services.image import map_publications, upload_sessions
from router.identification import segment
from router.model import routes as model_routes
from router.notifications import routes as notification_routes
from router.personal_tasks import routes as personal_task_routes
from router.identification import results as identification_results
from router.change import routes as change_results
from router.binary_change import routes as binary_change_tasks
from router.exports import routes as export_routes  # noqa: E402
from router.resource import routes as resource_routes  # noqa: E402  # Wait for database settings from load_dotenv().
from services.identification.lifecycle import recover_expired_processing_results
from services.notifications.retention import run_retention_cleanup
from services.exports.change_zip_lifecycle import ChangeZipLifecycle  # noqa: E402
from services.exports.lifecycle import VectorExportLifecycle  # noqa: E402
from services.exports.pdf_lifecycle import PdfReportLifecycle  # noqa: E402
from services.resource.heavy_tasks import LIMITS as HEAVY_TASK_LIMITS  # noqa: E402
from services.exports.report_thumbnails import ThumbnailPreparation  # noqa: E402
from services.sms.verification import SmsVerificationService
from services.change.orchestration import (
    scan_stale_changes,
    start_stale_scan,
    stop_change_orchestration,
)
from datetime import datetime, timezone


@asynccontextmanager
async def lifespan(app: FastAPI):
    async with async_engine.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    async with AsyncSessionLocal.begin() as db:
        await initialize_divisions(db)

    await recover_expired_processing_results(
        AsyncSessionLocal,
        now=datetime.now(timezone.utc),
    )
    await recovery.recover_cleanup_operations(AsyncSessionLocal)
    async with (
        login_threads(app),
        AsyncClient() as sms_http,
        AsyncClient(timeout=Timeout(10.0, connect=3.0), trust_env=False) as map_http,
    ):
        app.state.sms_verification = SmsVerificationService(AsyncSessionLocal, sms_http)
        app.state.geoserver_map_http = map_http
        app.state.vector_exports = VectorExportLifecycle(AsyncSessionLocal)
        app.state.pdf_reports = PdfReportLifecycle(AsyncSessionLocal)
        app.state.change_zip = ChangeZipLifecycle(AsyncSessionLocal)
        app.state.report_thumbnails = ThumbnailPreparation(AsyncSessionLocal)
        await app.state.vector_exports.recover()
        await app.state.pdf_reports.recover()
        await app.state.change_zip.recover()
        export_workers = [
            asyncio.create_task(app.state.vector_exports.run_queue()),
            asyncio.create_task(app.state.vector_exports.run_cleanup()),
            asyncio.create_task(app.state.pdf_reports.run_cleanup()),
            asyncio.create_task(app.state.change_zip.run_queue()),
            asyncio.create_task(app.state.change_zip.run_cleanup()),
            asyncio.create_task(app.state.report_thumbnails.run()),
            asyncio.create_task(app.state.report_thumbnails.run_cleanup()),
            *(asyncio.create_task(app.state.pdf_reports.run_queue()) for _ in range(HEAVY_TASK_LIMITS["shared_cpu"])),
        ]
        upload_sessions.start_tmp_cleanup_task(AsyncSessionLocal)
        recovery.start_cleanup_task(AsyncSessionLocal)
        notification_cleanup = asyncio.create_task(run_retention_cleanup(AsyncSessionLocal))
        try:
            await scan_stale_changes(include_recent=True)
            start_stale_scan()
            yield
        finally:
            for worker in export_workers:
                worker.cancel()
            await asyncio.gather(*export_workers, return_exceptions=True)
            notification_cleanup.cancel()
            with suppress(asyncio.CancelledError):
                await notification_cleanup
            await stop_change_orchestration()
            await map_publications.stop()
            await recovery.stop_cleanup_task()
            await upload_sessions.stop_tmp_cleanup_task()


app = FastAPI(lifespan=lifespan)
register_cors(app)
app.include_router(accounts.router)
app.include_router(images.router)
app.include_router(segment.router)
app.include_router(model_routes.router)
app.include_router(notification_routes.router)
app.include_router(personal_task_routes.router)
app.include_router(history.router)
app.include_router(identification_results.router)
app.include_router(change_results.router)
app.include_router(binary_change_tasks.router)
app.include_router(export_routes.router)
app.include_router(resource_routes.router)
register_exception_handlers(app)
