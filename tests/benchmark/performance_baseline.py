"""Opt-in Spec #17 baseline. Run only through the disposable PostgreSQL verifier."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager, contextmanager
from datetime import datetime, timezone
from importlib.metadata import version
import json
import os
from pathlib import Path
import platform
import secrets
import socket
import subprocess
from tempfile import TemporaryDirectory
from time import perf_counter, sleep

import httpx
import pytest
import uvicorn

from tests.benchmark.measurements import (
    CHANGE_ZIP_PATH, REQUEST_HEADER, ZIP_CONCURRENCY, RequestObserver, RequestTrace,
    milliseconds, sample_zip_round,
)


ROOT = Path(__file__).resolve().parents[2]
BASELINE = "6d16de7604ab48ca89209cfb4d0ac2c83686bf1f"
REPRODUCTION_COMMAND = (
    "python scripts/verify_torch_free_backend.py --level postgres tests/benchmark/performance_baseline.py -q -s"
)
WARMUPS = 1
REPEATS = 5
HTTP_TIMEOUT = 60


@contextmanager
def loopback_server(app):
    config = uvicorn.Config(
        app, loop="asyncio", lifespan="on", access_log=False, log_level="warning", timeout_graceful_shutdown=15,
    )
    server = uvicorn.Server(config)
    with socket.socket() as listener, ThreadPoolExecutor(max_workers=1) as executor:
        listener.bind(("127.0.0.1", 0))
        run = executor.submit(server.run, [listener])
        try:
            deadline = perf_counter() + 120
            while not server.started:
                if run.done():
                    run.result()
                    raise RuntimeError("隔离性能采集服务启动失败")
                if perf_counter() >= deadline:
                    raise RuntimeError("隔离性能采集服务启动超时")
                sleep(0.02)
            yield f"http://127.0.0.1:{listener.getsockname()[1]}"
        finally:
            server.should_exit = True
            run.result()


def version_metadata() -> dict:
    git = ["git", "-c", f"safe.directory={ROOT.as_posix()}"]
    head = subprocess.check_output([*git, "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    changed = subprocess.check_output([
        *git, "diff", "--name-only", BASELINE, "--",
        "main.py", "config", "crud", "models", "router", "services", "utils", "migrations",
    ], cwd=ROOT, text=True).splitlines()
    return {"head": head, "reference": BASELINE, "business_paths_changed_from_reference": changed}


def login(base_url, phone, password):
    with httpx.Client(base_url=base_url, trust_env=False, timeout=HTTP_TIMEOUT) as client:
        response = client.post("/api/users/login", json={"telNum": phone, "password": password})
        response.raise_for_status()
        data = response.json()["data"]
        assert data["userInfo"]["is_admin"] is False
        return {"Authorization": f"Bearer {data['token']}"}


def history_sample(client, observer, size, request_id, expected_versions, *, page=1):
    from tests.benchmark.seed import HISTORY_ROWS, REVISIONS

    trace = RequestTrace()
    observer.traces[request_id] = trace
    started = perf_counter()
    status = None
    failure = None
    rows = None
    total = None
    versions = []
    available = None
    try:
        response = client.get(
            "/api/identification-results/history", params={"page": page, "page_size": size},
            headers={REQUEST_HEADER: request_id},
        )
        elapsed = milliseconds(perf_counter() - started)
        status = response.status_code
        if status == 200:
            try:
                data = response.json()["data"]
                rows = len(data["items"])
                total = data["total"]
                versions = sorted({item["source"]["model"]["version"] for item in data["items"]})
                available = sum(item["model_available"] for item in data["items"])
                expected_available = size if expected_versions == [REVISIONS[0]] else size // len(REVISIONS)
                if (rows, total, versions, available, data["page"], data["page_size"]) != (
                    size, HISTORY_ROWS, expected_versions, expected_available, page, size,
                ):
                    failure = "unexpected_history_sample"
            except (ValueError, TypeError, KeyError):
                failure = "invalid_history_response"
        else:
            failure = "http_status"
    except httpx.RequestError as error:
        elapsed = milliseconds(perf_counter() - started)
        failure = type(error).__name__
    observer.traces.pop(request_id)
    return {
        "http_status": status, "failure": failure, "response_ms": elapsed, "returned_rows": rows,
        "parsed_response_ms": milliseconds(perf_counter() - started),
        "owner_total_rows": total, "versions": versions, "available_rows": available,
        "sql_statements": trace.sql_statements, "model_statements": trace.model_statements,
    }


def save_report(area: str, run_id: str, report: dict) -> None:
    directory = ROOT / "evidence" / "spec-17" / "baseline" / area
    directory.mkdir(parents=True, exist_ok=True)
    output = directory / f"{run_id}.json"
    with output.open("x", encoding="utf-8", newline="\n") as stream:
        json.dump(report, stream, ensure_ascii=False, indent=2)
        stream.write("\n")
    print(f"性能证据：{output.relative_to(ROOT).as_posix()}", flush=True)


@pytest.fixture
def scratch(tmp_path):
    with TemporaryDirectory(prefix="baseline-", dir=tmp_path) as temporary, pytest.MonkeyPatch.context() as patch:
        patch.chdir(temporary)
        yield Path(temporary)


@contextmanager
def benchmark_server(monkeypatch, scratch, *, additional_change_owners=(), wrap=None):
    from sqlalchemy import event
    from tests.benchmark.seed import seed

    artifact_root = scratch / "artifacts"
    for key, directory in (
        ("CHANGE_RESULT_ARTIFACT_DIR", artifact_root),
        ("CHANGE_ZIP_EXPORT_DIR", scratch / "change-zip-exports"),
        ("CHANGE_INPUT_SNAPSHOT_DIR", scratch / "snapshots"),
        ("CLASSIFICATION_RESULT_DIR", scratch / "classifications"),
        ("MODEL_ASSET_DIR", scratch / "models"),
    ):
        monkeypatch.setenv(key, str(directory))
    monkeypatch.setenv("PYTHON_DOTENV_DISABLED", "1")
    monkeypatch.setenv("JWT_SECRET_KEY", secrets.token_hex(32))
    monkeypatch.setenv("JWT_ALGORITHM", "HS256")
    monkeypatch.setenv("JWT_ACCESS_TOKEN_EXPIRE_HOURS", "1")
    monkeypatch.setenv("SQL_ECHO", "false")
    password = "A1-" + secrets.token_urlsafe(12)

    from config.db_config import AsyncSessionLocal, async_engine
    from main import app

    fixture = {}
    original_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def seeded_lifespan(application):
        try:
            async with original_lifespan(application):
                async with AsyncSessionLocal() as db:
                    fixture.update(await seed(db, artifact_root, password, additional_change_owners=additional_change_owners))
                yield
        finally:
            await async_engine.dispose()

    observer = RequestObserver()
    monkeypatch.setattr(app.router, "lifespan_context", seeded_lifespan)
    event.listen(async_engine.sync_engine, "before_cursor_execute", observer.count_sql)
    try:
        application = observer.wrap(app)
        with loopback_server(wrap(application) if wrap is not None else application) as base_url:
            yield base_url, password, observer, fixture
    finally:
        event.remove(async_engine.sync_engine, "before_cursor_execute", observer.count_sql)


@pytest.mark.postgres
@pytest.mark.usefixtures("isolated_postgres")
def test_collect_baseline(monkeypatch, scratch):
    # The shared pytest hooks verify the live database identity before collecting this case.
    from tests.benchmark.seed import CHANGE_REQUEST, HISTORY_GROUPS, HISTORY_ROWS, REVISIONS

    version_info = version_metadata()
    history = []
    zip_results = []
    failure_count = 0
    with benchmark_server(monkeypatch, scratch) as (base_url, password, observer, fixture):
        for group, phone in HISTORY_GROUPS.items():
            credentials = login(base_url, phone, password)
            with httpx.Client(base_url=base_url, headers=credentials, trust_env=False, timeout=HTTP_TIMEOUT) as client:
                revisions = [REVISIONS[0]] if group == "same-version" else list(REVISIONS)
                for size in (20, 100):
                    for index in range(WARMUPS + REPEATS):
                        sample = history_sample(client, observer, size, f"{group}-{size}-{index}", revisions)
                        history.append({"group": group, "page_size": size, "warmup": index < WARMUPS,
                                        "iteration": index + 1, **sample})
                        failure_count += int(sample["failure"] is not None or sample["sql_statements"] == 0)

        paths = {
            "current": f"/api/change-results/{CHANGE_REQUEST}/download.zip",
            "history": f"/api/change-results/history/{fixture['change_result_id']}/download.zip",
        }
        result_id = str(fixture["change_result_id"])
        other_credentials = login(base_url, HISTORY_GROUPS["mixed-versions"], password)
        with httpx.Client(base_url=base_url, headers=other_credentials, trust_env=False, timeout=HTTP_TIMEOUT) as other:
            other_status = {entry: other.get(path).status_code for entry, path in paths.items()}
            other_status["submit"] = other.post(CHANGE_ZIP_PATH, json={"result_id": result_id}).status_code
        failure_count += sum(status != 404 for status in other_status.values())

        credentials = login(base_url, HISTORY_GROUPS["same-version"], password)
        with httpx.Client(base_url=base_url, headers=credentials, trust_env=False, timeout=HTTP_TIMEOUT) as client:
            for index in range(1 + REPEATS):
                batch = sample_zip_round(client, result_id)
                zip_results.append({"operation": "create" if index == 0 else "reuse", "iteration": index + 1, **batch})
                failure_count += int(batch["failure"] is not None)
                failure_count += sum(item["failure"] is not None for item in batch["downloads"])
                failure_count += int(sum(item.get("created", False) for item in batch["submissions"]) != (index == 0))
            owner_status = {entry: client.get(path).status_code for entry, path in paths.items()}
            failure_count += sum(status != 200 for status in owner_status.values())
    zip_root = scratch / "change-zip-exports"
    zip_leftovers = sum(path.name not in ("result.zip", "receipt.json") for path in zip_root.glob("*/*"))
    failure_count += zip_leftovers
    timestamp = datetime.now(timezone.utc)
    run_id = timestamp.strftime("%Y%m%dT%H%M%S%fZ")
    metadata = {
        "run_utc": timestamp.isoformat(), "versions": version_info, "reproduction_command": REPRODUCTION_COMMAND,
        "warmups_per_case": WARMUPS, "repeats_per_case": REPEATS,
        "environment": {
            "system": platform.system(), "system_version": platform.version(), "architecture": platform.machine(),
            "logical_cpus": os.cpu_count(), "processor": platform.processor(), "python": platform.python_version(),
            "packages": {name: version(name) for name in (
                "asyncpg", "fastapi", "httpx", "numpy", "pillow", "rasterio", "sqlalchemy", "uvicorn",
            )},
            "postgres": fixture["postgres_version"], "postgis": fixture["postgis_version"],
            "app_workers": 1, "database": "disposable PostgreSQL/PostGIS", "transport": "loopback HTTP",
        },
    }
    save_report("history", run_id, {
        **metadata, "path": "/api/identification-results/history", "page": 1,
        "permission": "two independently authenticated non-admin owners", "rows_per_owner": HISTORY_ROWS,
        "samples": history,
    })
    save_report("zip", run_id, {
        **metadata, "paths": {
            "current": "/api/change-results/{request_id}/download.zip",
            "history": "/api/change-results/history/{result_id}/download.zip",
        },
        "zip_job_path": CHANGE_ZIP_PATH, "sample": fixture["zip_sample"], "zip_concurrency": ZIP_CONCURRENCY,
        "warmups_per_case": 0, "repeats_per_case": {"create": 1, "reuse": REPEATS},
        "permission": "authenticated non-admin owner", "other_user_download_http_status": other_status,
        "owner_download_http_status": owner_status, "leftover_temporary_archives": zip_leftovers, "samples": zip_results,
    })
    assert not failure_count, f"存在 {failure_count} 项采集或完整性失败，见性能证据中的对应轮次"
