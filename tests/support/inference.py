"""Shared inference integration fixture and controlled container helpers."""

import asyncio
from contextlib import contextmanager
import json
import os
from pathlib import Path
import subprocess
import sys
from threading import Event
from time import monotonic, sleep
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import numpy as np
import psycopg2
from psycopg2 import sql
import pytest
import rasterio
from rasterio.transform import from_origin
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.support.worker_fixtures import GPU_IMAGE, gpu_package


def pause_input_preparation(monkeypatch, source: Path, *, before_file_recheck: bool = False) -> tuple[Event, Event]:
    from services.image import inputs

    source = source.resolve()
    paused, resume = Event(), Event()

    def wait_at_source(path: Path) -> None:
        if path == source and not paused.is_set():
            paused.set()
            assert resume.wait(10)

    if before_file_recheck:
        digest = inputs._verified_digest

        def pause_after_digest(path, *args, **kwargs):
            result = digest(path, *args, **kwargs)
            wait_at_source(path)
            return result

        monkeypatch.setattr(inputs, "_verified_digest", pause_after_digest)
    else:
        prepare = inputs._prepare_input

        def pause_after_check(*args, **kwargs):
            prepared = prepare(*args, **kwargs)
            wait_at_source(prepared.path)
            return prepared

        monkeypatch.setattr(inputs, "_prepare_input", pause_after_check)
    return paused, resume


@pytest.fixture(params=["migration", "orm"])
def inference_env(isolated_postgres, tmp_path, request, monkeypatch):
    from config.db_config import get_db
    from main import app as metadata_app  # noqa: F401
    from models.Base import Base
    from router.identification import results as identification_results
    from router.identification import segment
    from router.change import routes as change_results
    from router.binary_change import routes as binary_change_tasks
    from router.exports import routes as vector_exports
    from router.model import routes as model_routes
    from router.accounts import routes as accounts
    from router.history import routes as history
    from router.notifications import routes as notifications
    from router.personal_tasks import routes as personal_tasks
    from services.change import mapping_execution
    from services.image import upload_sessions
    from services.exports.change_zip_lifecycle import ChangeZipLifecycle
    from services.exports.lifecycle import VectorExportLifecycle
    from services.exports.pdf_lifecycle import PdfReportLifecycle
    from services.resource import cleanup
    from utils.security.get_user_by_token import get_current_user
    from services.model.storage import LocalModelAssetStore, get_model_asset_store

    schema = "infer60_" + uuid4().hex
    connection = psycopg2.connect(os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1))
    connection.autocommit = True
    with connection.cursor() as cursor:
        cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
        cursor.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
    engine = create_engine(os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql+psycopg2://", 1),
                           connect_args={"options": f"-csearch_path={schema},public"})
    Base.metadata.create_all(engine, checkfirst=False)
    if request.param in ("migration", "migration_014"):
        with connection.cursor() as cursor:
            cursor.execute("ALTER TABLE classification_results DROP COLUMN inference_job_id")
            cursor.execute(
                "CREATE UNIQUE INDEX uq_classification_results_user_identity "
                "ON classification_results (user_id, identity_sha256)"
            )
            cursor.execute("DROP TABLE inference_jobs")
            cursor.execute("DROP TABLE binary_change_results")
            cursor.execute(Path("migrations/013_inference_jobs.sql").read_text(encoding="utf-8"))
            cursor.execute(Path("migrations/014_binary_change_tasks.sql").read_text(encoding="utf-8"))
            if request.param == "migration":
                cursor.execute(Path("migrations/015_release_finished_identification_jobs.sql").read_text(encoding="utf-8"))
            cursor.execute(Path("migrations/019_inference_job_execution_stage.sql").read_text(encoding="utf-8"))
            cursor.execute(Path("migrations/023_classification_result_jobs.sql").read_text(encoding="utf-8"))
            cursor.execute("DROP TABLE inference_worker_status")
            cursor.execute(Path("migrations/026_inference_recovery.sql").read_text(encoding="utf-8"))
            cursor.execute(Path("migrations/028_inference_progress_updated_at.sql").read_text(encoding="utf-8"))
            cursor.execute(Path("migrations/039_binary_change_requests.sql").read_text(encoding="utf-8"))
            cursor.execute(Path("migrations/046_running_task_stops.sql").read_text(encoding="utf-8"))
            cursor.execute(Path("migrations/047_binary_result_repairs.sql").read_text(encoding="utf-8"))
            cursor.execute("DROP TABLE pdf_report_exports")
            cursor.execute(Path("migrations/048_pdf_report_exports.sql").read_text(encoding="utf-8"))
            cursor.execute(Path("migrations/050_pdf_report_versions.sql").read_text(encoding="utf-8"))
            cursor.execute("DROP TABLE change_zip_exports")
            cursor.execute(Path("migrations/051_change_zip_exports.sql").read_text(encoding="utf-8"))
            cursor.execute(Path("migrations/052_export_history_cleanup.sql").read_text(encoding="utf-8"))
    async_engine = create_async_engine(os.environ["DATABASE_URL"], poolclass=NullPool,
                                     connect_args={"server_settings": {"search_path": schema + ",public"}})
    sessions = async_sessionmaker(async_engine, expire_on_commit=False)
    monkeypatch.setattr(mapping_execution, "AsyncSessionLocal", sessions)
    with connection.cursor() as cursor:
        cursor.execute("INSERT INTO user_info (username, phone, password, is_admin) VALUES ('inference', '13900000060', 'fixture', true) RETURNING id")
        user_id = cursor.fetchone()[0]
    source = tmp_path / "source.tif"
    with rasterio.open(source, "w", driver="GTiff", width=9, height=7, count=3, dtype="uint8", crs="EPSG:4528",
                       transform=from_origin(500000, 3200000, .8, .8), nodata=0) as ds:
        pixels = np.full((3, 7, 9), 5, dtype=np.uint8)
        pixels[:, 1, 2] = 0
        ds.write(pixels)
    with connection.cursor() as cursor:
        cursor.execute("INSERT INTO images (user_id,image_name,img_path) VALUES (%s,'真实影像',%s) RETURNING id", (user_id, str(source)))
        image_id = cursor.fetchone()[0]
    application = FastAPI()
    from utils.web.exception_handler import register_exception_handlers
    register_exception_handlers(application)
    for router in (model_routes.router, history.router, identification_results.router, segment.router,
                   binary_change_tasks.router, change_results.router, accounts.router,
                   personal_tasks.router, notifications.router, vector_exports.router):
        application.include_router(router)
    application.state.vector_exports = VectorExportLifecycle(sessions)
    application.state.pdf_reports = PdfReportLifecycle(sessions)
    application.state.change_zip = ChangeZipLifecycle(sessions)

    async def db():
        async with sessions() as session:
            yield session

    user = SimpleNamespace(id=user_id, is_admin=True, token_version=0)
    store = LocalModelAssetStore(tmp_path / "assets")
    monkeypatch.setenv("MODEL_ASSET_DIR", str(store.root))
    application.dependency_overrides[get_db] = db
    application.dependency_overrides[get_current_user] = lambda: user
    application.dependency_overrides[get_model_asset_store] = lambda: store
    artifact_root = tmp_path / "artifacts"
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "isolated-tmp-uploads")
    monkeypatch.setenv("CHANGE_RESULT_ARTIFACT_DIR", str(artifact_root))
    monkeypatch.setattr(cleanup, "OPERATION_DIR", tmp_path / "operations")
    monkeypatch.setenv("CLASSIFICATION_RESULT_DIR", str(tmp_path / "results"))
    monkeypatch.setenv("VECTOR_EXPORT_DIR", str(tmp_path / "vector_exports"))
    monkeypatch.setenv("PDF_EXPORT_DIR", str(tmp_path / "pdf_report_exports"))
    monkeypatch.setenv("CHANGE_ZIP_EXPORT_DIR", str(tmp_path / "change_zip_exports"))
    try:
        with TestClient(application) as client:
            yield SimpleNamespace(connection=connection, client=client, sessions=sessions, store=store,
                                  source=source, image_id=image_id, root=tmp_path, user=user,
                                  binary_root=artifact_root / "binary-change")
    finally:
        asyncio.run(async_engine.dispose())
        engine.dispose()
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(schema)))
        connection.close()


def switch_owner(env):
    with env.connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO user_info (username,phone,password,is_admin) "
            "VALUES ('陌生用户','13900000061','fixture',false) RETURNING id"
        )
        env.user.id = cursor.fetchone()[0]
    env.user.is_admin = False


def wait_for_blocked_request(env, blocker_pid, response):
    deadline = monotonic() + 5
    with env.connection.cursor() as cursor:
        while monotonic() < deadline:
            cursor.execute(
                "SELECT pid FROM pg_stat_activity WHERE datname = current_database() AND %s = ANY(pg_blocking_pids(pid))",
                (blocker_pid,),
            )
            if cursor.fetchone() is not None:
                return
            assert not response.done(), "并发请求应等待持锁事务"
            sleep(0.02)
    pytest.fail("PostgreSQL 中未观察到请求等待持锁事务")


def register(env, *, case="success", paired=False, version="1.0.0", image_digest=GPU_IMAGE):
    response = env.client.post("/api/models/upload", data={"model_name": "推理" + uuid4().hex[:8]},
                               files={"file": ("model.zip", gpu_package(case, paired=paired, version=version), "application/zip")})
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE id=%s", (image_digest, data["version_id"]))
        cursor.execute("UPDATE system_models SET production_version_id=%s WHERE id=%s", (data["version_id"], data["model_id"]))
    return data


class Containers:
    def __init__(self):
        self.assigned_devices = None
        self.cleaned = []
        self.failure = None
        self.used_devices = []
        self.started, self.release = Event(), Event()
        self.release.set()

    def prepare_inference(self, manifest, dependency_sha256, image_digest):
        return image_digest, "verified"

    def gpu_candidates(self, manifest, digest):
        return ["GPU-fixture-0", "GPU-fixture-1"]

    def validate(self, manifest, image_digest, workspace, name, *, source_path, cleanup_on_exit,
                 on_inference_started=None, check_stopped=None):
        from model_worker.runtime import RuntimeFailure
        assert not cleanup_on_exit
        self.used_devices.append(list(self.assigned_devices))
        self.started.set()
        if not self.release.wait(20):
            raise RuntimeError("test did not release controlled container")
        if self.failure is not None:
            raise RuntimeFailure(self.failure, "受控容器失败")
        if on_inference_started is not None:
            on_inference_started()
        output = workspace / "output"
        output.mkdir()
        with rasterio.open(source_path) as source:
            profile = source.profile.copy()
            profile.update(count=1, dtype="uint8", nodata=255)
            with rasterio.open(output / "mask.tif", "w", **profile) as target:
                data = np.ones((source.height, source.width), dtype=np.uint8)
                data[(source.read_masks() == 0).any(axis=0)] = 255
                target.write(data, 1)
        return {"valid_pixels": 62}, "success"

    def cleanup(self, name):
        self.cleaned.append(name)


def worker(env, runtime):
    from inference_worker.worker import InferenceWorker
    return InferenceWorker(env.sessions, env.store, runtime, env.root / "jobs", env.root / "results")


def submit(env, model):
    response = env.client.post("/api/identification-results", json={"image_id": env.image_id, "model_id": model["model_id"]})
    assert response.status_code == 202, response.text
    return response.json()["data"]["result_id"]


def run_standalone_cli(env, config: dict | Path, *arguments, module="inference_worker", controlled_docker=None):
    with start_standalone_cli(env, config, *arguments, module=module, controlled_docker=controlled_docker) as process:
        stdout, stderr = process.communicate(timeout=180)
    return subprocess.CompletedProcess(process.args, process.returncode, stdout, stderr)


@contextmanager
def start_standalone_cli(env, config: dict | Path, *arguments, module="inference_worker", controlled_docker=None):
    """Fresh interpreter and actual module CLI with an isolated DB schema.

    The parent fixture imports Web for schema setup. No model modules are
    inherited by this process, and the child asserts Web/Torch stay unloaded.
    """
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT current_schema()")
        schema = cursor.fetchone()[0]
    env_file = env.root / "cli.env"
    env_file.write_text("\n".join(f"{key}={json.dumps(value)}" for key, value in {
        "DATABASE_URL": os.environ["DATABASE_URL"], "MODEL_ASSET_DIR": str(env.store.root),
        "CLASSIFICATION_RESULT_DIR": str(env.root / "results"),
        "CHANGE_RESULT_ARTIFACT_DIR": str(env.binary_root.parent),
    }.items()) + "\n", encoding="utf-8")
    env_file.chmod(0o600)
    if isinstance(config, Path):
        config_file = config
    else:
        config_file = env.root / "cli-config.json"
        config_file.write_text(json.dumps(config), encoding="utf-8")
    # run_module uses the same __main__ entrypoint as `python -m`. Database
    # connection setup is the external boundary replaced for this test schema.
    code = '''import os, runpy, sys
from dotenv import dotenv_values
from sqlalchemy.ext.asyncio import create_async_engine, async_sessionmaker
from tests.support.postgres import require_isolated_postgres

worker_env = dotenv_values(sys.argv[sys.argv.index("--env-file") + 1], interpolate=False)
effective_env = dict(os.environ)
for key in ("DATABASE_URL", "PGHOSTADDR", "PGSERVICE"):
    if worker_env.get(key) is not None:
        effective_env[key] = worker_env[key]
target = require_isolated_postgres(effective_env)

from config import db_config
schema = os.environ["CLI_TEST_SCHEMA"]
db_config.async_engine = create_async_engine(target, connect_args={"server_settings": {
    "search_path": schema + ",public", "application_name": schema + "-cli",
}})
db_config.AsyncSessionLocal = async_sessionmaker(db_config.async_engine, expire_on_commit=False)
if behavior := os.environ.get("CLI_TEST_CONTROLLED_DOCKER"):
    from model_worker import runtime
    from tests.support.worker_cli import ControlledDocker
    docker = ControlledDocker(behavior)
    runtime._command = docker
    if pause := os.environ.get("CLI_TEST_PAUSE_CONTAINER_START"):
        from pathlib import Path
        from time import monotonic, sleep

        def pause_start(arguments, **kwargs):
            if arguments[:2] == ["docker", "start"]:
                Path(pause, "entered").touch()
                deadline = monotonic() + 20
                while not Path(pause, "release").exists():
                    if monotonic() >= deadline:
                        raise RuntimeError("test did not release the controlled container")
                    sleep(.05)
            return docker(arguments, **kwargs)

        runtime._command = pause_start
sys.argv[0] = module = os.environ["CLI_TEST_MODULE"]
runpy.run_module(module, run_name="__main__")
assert "main" not in sys.modules and "torch" not in sys.modules and "torchvision" not in sys.modules
'''
    environment = dict(os.environ, CLI_TEST_SCHEMA=schema, CLI_TEST_MODULE=module,
                       CLI_TEST_CONTROLLED_DOCKER=controlled_docker or "", PYTHONUTF8="1")
    with subprocess.Popen(
        [sys.executable, "-c", code, "--env-file", str(env_file), "--config", str(config_file),
         "--work-dir", str(env.root / "jobs"), *arguments],
        cwd=Path(__file__).resolve().parents[2], env=environment,
        stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True, encoding="utf-8",
    ) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.kill()
                process.communicate(timeout=10)
