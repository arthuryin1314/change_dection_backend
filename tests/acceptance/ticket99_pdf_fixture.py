"""Isolated PostGIS and small GeoTIFF fixtures for the #99 Chrome workflow.

Run from the backend repository:
    python -m tests.acceptance.ticket99_pdf_fixture serve --directory .tmp/pdf99-example --port 0
    python -m tests.acceptance.ticket99_pdf_fixture stop --directory .tmp/pdf99-example
    python -m tests.acceptance.ticket99_pdf_fixture check --directory .tmp/pdf99-example
"""
import asyncio
from contextlib import suppress
from datetime import date, datetime, timedelta, timezone
from io import BytesIO
import json
import os
from pathlib import Path
from uuid import uuid4

from sqlalchemy import select
from sqlalchemy.orm import undefer

from tests.benchmark.server import __main__ as benchmark, fixtures
from tests.support.binary_change import BinaryContainers
from tests.support.model_package_fixtures import change_manifest
from tests.support.postgres import require_isolated_postgres
from tests.support.worker_fixtures import GPU_IMAGE, zipped


async def seed_results(sessions, store, count, scratch, images):
    from inference_worker.worker import InferenceWorker
    from models.binary_change_results import BinaryChangeResult
    from models.change_results import ChangeResult
    from models.system_models import SystemModel, SystemModelVersion
    from schemas.binary_change.contracts import CreateBinaryChangeTask
    from services.binary_change.submissions import submit_binary_task
    from services.model.packages import parse_model_package

    assert count == 2 and images is None
    accounts = await seed_a1_accounts(sessions, store, count, scratch, images)
    owner = accounts[0]
    manifest = change_manifest(alignment="first-grid-nearest/v1", threshold=0.25)
    archive = zipped(manifest, {"adapter.py": b"fixture", "weights/model.pth": b"first", "config.json": b"{}"})
    async with sessions.begin() as db:
        model = SystemModel(model_type="change-detection", model_name="A1 合成二值模型")
        db.add(model)
        await db.flush()
        with parse_model_package(BytesIO(archive)) as package:
            version = SystemModelVersion(
                model_id=model.id, version=package.manifest.version, status="AVAILABLE", framework="pytorch",
                input_description="A1 synthetic raster; no GPU model",
                input_bands=manifest["input_bands"], resource_requirements=manifest["resources"],
                code_config_sha256=package.code_config_sha256, weight_sha256=package.weight_sha256,
                package_sha256=package.package_sha256, dependency_sha256=package.dependency_sha256,
                manifest_sha256=package.manifest_sha256, manifest=manifest, image_digest=GPU_IMAGE,
                storage_key=store.put(package.assets),
                asset_index=[{"path": asset.path, "sha256": asset.sha256, "size": asset.size}
                             for asset in package.assets],
            )
        db.add(version)
        await db.flush()
        model.production_version_id = version.id
        binary_model_id = model.id

    worker = InferenceWorker(sessions, store, fixtures.SyntheticContainer(), scratch / "jobs",
                             scratch / "classifications")

    async def run_classifications():
        while True:
            if not await worker.run_once():
                await asyncio.sleep(0.05)

    classification_worker = asyncio.create_task(run_classifications())
    try:
        await fixtures.prepare_history(sessions, owner)
        async with asyncio.timeout(30):
            while True:
                async with sessions() as db:
                    result = await db.get(ChangeResult, owner["historyResultId"])
                    if result.mapping_status == "SUCCEEDED":
                        break
                    assert result.mapping_status != "FAILED", result.error_code
                await asyncio.sleep(0.05)
    finally:
        classification_worker.cancel()
        with suppress(asyncio.CancelledError):
            await classification_worker

    async with sessions() as db:
        row, _ = await submit_binary_task(db, owner["id"], CreateBinaryChangeTask(
            request_id=uuid4(), model_id=binary_model_id, before_image_id=owner["beforeImageId"],
            after_image_id=owner["afterImageId"],
        ))
        owner["binaryTaskId"] = row.id
    worker = InferenceWorker(sessions, store, BinaryContainers(), scratch / "jobs", scratch / "classifications")
    assert await worker.run_once(), "binary fixture was not consumed"
    async with sessions() as db:
        row = await db.get(BinaryChangeResult, owner["binaryTaskId"])
        assert row.succeeded_at is not None, "binary fixture did not finish"
    owner["binaryModelId"] = binary_model_id
    return accounts


async def command(scratch, owner, request):
    from config.db_config import AsyncSessionLocal
    from models.change_results import ChangeResult
    from models.images import Image
    from models.inference_jobs import InferenceJob
    from models.notifications import OperationNotification
    from models.pdf_report_exports import PdfReportExport
    from services.binary_change.artifacts import binary_artifact_path, binary_storage_root
    from services.change.artifacts import ARTIFACT_FILES
    from services.change.storage import artifact_root
    from services.exports.pdf_artifacts import product

    action = request["action"]
    async with AsyncSessionLocal.begin() as db:
        assert db.bind.url == require_isolated_postgres(os.environ)
        if action == "metadata":
            image = await db.get(Image, owner["beforeImageId"])
            assert image.user_id == owner["id"]
            if "name" in request:
                image.image_name = request["name"]
            if "date" in request:
                image.capture_date = date.fromisoformat(request["date"])
            if "region" in request:
                image.region_name = request["region"]
            return True
        if action == "stats":
            reports = (await db.scalars(select(PdfReportExport).options(undefer(PdfReportExport.snapshot))
                                        .order_by(PdfReportExport.id))).all()
            notifications = (await db.execute(select(
                OperationNotification.target_id, OperationNotification.outcome,
            ).where(OperationNotification.operation_type == "pdf_report"))).all()
            jobs = (await db.scalars(select(InferenceJob.id).order_by(InferenceJob.id))).all()
            return {
                "reports": [{
                    "id": row.id, "task": row.task_id, "source": row.source, "unit": row.unit,
                    "status": row.status, "snapshot": row.snapshot is not None,
                    "generated": row.generated_at.isoformat() if row.generated_at else None,
                    "product": product(row.id).is_file(), "cleaned": row.cleaned_at is not None,
                } for row in reports],
                "notifications": [list(row) for row in notifications],
                "inferenceJobs": list(jobs),
            }
        if action == "expire":
            row = await db.get(PdfReportExport, request["id"])
            assert row.user_id == owner["id"] and row.status == "ready"
            row.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            return True
        if request.get("file") == "pdf":
            row = await db.get(PdfReportExport, request["id"])
            assert row.user_id == owner["id"]
            path = product(row.id)
        elif request["file"] == "binary":
            path = binary_artifact_path(binary_storage_root(), owner["binaryTaskId"])
        elif request["file"] == "transfer":
            result_id = owner["historyResultId"]
            row = await db.get(ChangeResult, result_id)
            assert row.user_id == owner["id"]
            path = artifact_root() / str(result_id) / ARTIFACT_FILES["visualization_png"][0]
        else:
            image = await db.get(Image, owner["beforeImageId"])
            assert image.user_id == owner["id"]
            path = Path(image.img_path)
        assert path.resolve().is_relative_to(scratch)
        missing = path.with_name(path.name + ".missing-ticket99")
        if action == "corrupt":
            assert request["file"] == "pdf"
            path.write_bytes(b"Corrupt PDF fixture")
        elif action == "damage":
            path.rename(missing)
        elif action == "restore":
            missing.rename(path)
        else:
            raise ValueError(f"Unknown fixture command: {action}")
        return True


async def serve(directory, scratch, listener, events, args):
    require_isolated_postgres(os.environ)
    os.environ.update(PDF_EXPORT_DIR=str(scratch / "pdf"), VECTOR_EXPORT_DIR=str(scratch / "vector"),
                      NO_PROXY="localhost,127.0.0.1")
    from services.exports.pdf_lifecycle import PdfReportLifecycle

    owner_ready = asyncio.Event()
    owner = {}
    gate = asyncio.Event()
    gate.set()
    claim = PdfReportLifecycle._claim

    async def seed(*params):
        accounts = await seed_results(*params)
        owner.update(accounts[0])
        owner_ready.set()
        return accounts

    async def claim_when_released(self, export_id, user_id):
        snapshot = await claim(self, export_id, user_id)
        if snapshot is not None:
            # Leave the normal claim and rendering paths intact, but make faults after acceptance reproducible.
            await gate.wait()
        return snapshot

    async def control_loop():
        await owner_ready.wait()
        command_file = directory / "command.json"
        while not (directory / "stop").exists():
            if command_file.exists():
                request = json.loads(command_file.read_text(encoding="utf-8"))
                command_file.unlink()
                if request["action"] == "pause":
                    gate.clear()
                    result = True
                elif request["action"] == "resume":
                    gate.set()
                    result = True
                else:
                    try:
                        result = await command(scratch, owner, request)
                    except Exception as error:
                        result = {"error": f"{type(error).__name__}: {error}"}
                benchmark._write_json(directory / "response.json", result)
            await asyncio.sleep(0.03)

    original_seed = fixtures.seed_accounts
    fixtures.seed_accounts = seed
    # seed_results uses the underlying A1 account/image factory before this wrapper runs.
    PdfReportLifecycle._claim = claim_when_released
    args.accounts, args.scenario = 2, "small"
    probe = asyncio.create_task(control_loop())
    try:
        await start_benchmark(directory, scratch, listener, events, args)
    finally:
        gate.set()
        probe.cancel()
        with suppress(asyncio.CancelledError):
            await probe
        fixtures.seed_accounts = original_seed
        PdfReportLifecycle._claim = claim


seed_a1_accounts = fixtures.seed_accounts
start_benchmark = benchmark._serve


if __name__ == "__main__":
    benchmark._serve = serve
    benchmark.main()
