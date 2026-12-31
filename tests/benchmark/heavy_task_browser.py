"""Opt-in #69 browser comparison, run with the disposable PostgreSQL verifier."""

import asyncio
from contextlib import ExitStack, asynccontextmanager, contextmanager
from hashlib import sha256
from importlib.util import find_spec
from itertools import count
import json
import os
from pathlib import Path
from secrets import token_hex
import shutil
import subprocess
from threading import active_count
from time import perf_counter
from uuid import uuid4
from unittest.mock import patch

import pytest
from sqlalchemy import event

from tests.benchmark.baseline.upload.server_setup import CHUNK_PATH, configure_geoserver, observe_upload_storage, observe_uploads
from tests.benchmark.heavy_task_summary import paired_summary, scheduler_summary, work_windows
from tests.benchmark.imagery_browser import observe_imagery, verify_downloads
from tests.benchmark.imagery_history_fixtures import seed_history_assets, seed_progress_inputs
from tests.benchmark.measurements import REQUEST_HEADER
from tests.benchmark.performance_baseline import loopback_server
from tests.benchmark.server.events import ServerEvents, request_context


LIMITS_MS = {"history": 1000, "progress": 1000, "history-page": 1000, "progress-page": 1000, "map": 2000}


def tag_browser_requests(app, run_id, accounts):
    aliases = {account["alias"].encode("ascii") for account in accounts}
    sequence = count(1)

    async def tagged(scope, receive, send):
        if scope["type"] == "http":
            alias = dict(scope["headers"]).get(b"x-a6-actor")
            if alias in aliases:
                path = scope["path"]
                if path.endswith("/report.pdf") or (scope["method"] == "POST" and path == "/api/exports/pdf"):
                    business = "report"
                elif path == "/api/exports/pdf" or path.startswith("/api/exports/pdf/"):
                    business = "report-read"
                elif CHUNK_PATH.fullmatch(path):
                    business = "chunk"
                elif scope["method"] == "POST" and path == "/api/images":
                    business = "merge"
                else:
                    business = "reader"
                request_tag = f"{run_id}/{alias.decode('ascii')}/{business}/1/{next(sequence)}".encode("ascii")
                scope = {**scope, "headers": [*scope["headers"], (REQUEST_HEADER.encode("ascii"), request_tag)]}
        await app(scope, receive, send)

    return tagged


@contextmanager
def observe_connections(events, pool):
    def checkout(_dbapi, record, _proxy):
        record.info["a6_checkout"] = (perf_counter(), request_context.get())

    def checkin(_dbapi, record):
        measured = record.info.pop("a6_checkout", None)
        if measured is not None:
            started, context = measured
            events.write("connection_returned", holdMs=(perf_counter() - started) * 1000, **(context or {}))

    event.listen(pool, "checkout", checkout)
    event.listen(pool, "checkin", checkin)
    try:
        yield
    finally:
        event.remove(pool, "checkout", checkout)
        event.remove(pool, "checkin", checkin)


async def probe_loop(events, pool):
    previous = perf_counter()
    while True:
        await asyncio.sleep(0.05)
        now = perf_counter()
        events.write("loop_sample", delayMs=max(0.0, (now - previous) * 1000 - 50),
                     checkedOut=pool.checkedout(), checkedIn=pool.checkedin(), threads=active_count())
        previous = now


@contextmanager
def observe_slots(events):
    if find_spec("services.resource.heavy_tasks") is None:
        yield {}
        return
    from services.resource.heavy_tasks import LIMITS, heavy_tasks

    original = heavy_tasks.slot

    @asynccontextmanager
    async def measured(resource, user_id, task_id=None):
        events.emit("slot_requested", resource=resource, taskId=str(task_id))
        try:
            async with original(resource, user_id, task_id) as slot:
                events.emit("slot_acquired", resource=resource, taskId=str(task_id))
                yield slot
        finally:
            events.emit("slot_released", resource=resource, taskId=str(task_id))

    with patch.object(heavy_tasks, "slot", measured):
        yield LIMITS


@contextmanager
def observe_host(config, output):
    commands = [[config["resource_python"], str(Path(__file__).with_name("heavy_task_resources.py")), str(os.getpid())]]
    nvidia_smi = shutil.which("nvidia-smi")
    if nvidia_smi:
        commands.append([nvidia_smi, "--query-gpu=timestamp,memory.used,memory.total,utilization.gpu",
                         "--format=csv,noheader,nounits", "--loop=1"])
    with ExitStack() as stack:
        for command, file in zip(commands, ("resources.jsonl", "gpu.csv")):
            stream = stack.enter_context((output / file).open("x", encoding="utf-8"))
            sampler = subprocess.Popen(command, cwd=output, stdout=stream, stderr=subprocess.DEVNULL,
                                       creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0))

            def stop(proc):
                if proc.poll() is None:
                    proc.terminate()
                proc.wait(timeout=10)

            stack.callback(stop, sampler)
        yield


@pytest.mark.postgres
@pytest.mark.usefixtures("isolated_postgres")
def test_collect_heavy_task_browser(monkeypatch, tmp_path):
    config = json.loads(Path(os.environ["A6_BROWSER_CONFIG"]).read_text(encoding="utf-8-sig"))
    config["pair"] = json.loads(Path(config["pair_evidence"]).read_text(encoding="utf-8"))
    output = Path(config["output"]).resolve()
    output.mkdir(parents=True, exist_ok=False)
    run_id = uuid4().hex
    artifacts, classifications = tmp_path / "artifacts", tmp_path / "classifications"
    for key, value in {
        "CHANGE_RESULT_ARTIFACT_DIR": artifacts, "CLASSIFICATION_RESULT_DIR": classifications,
        "CHANGE_INPUT_SNAPSHOT_DIR": tmp_path / "snapshots", "MODEL_ASSET_DIR": tmp_path / "models",
        "PDF_EXPORT_DIR": tmp_path / "pdf-exports",
        "PYTHON_DOTENV_DISABLED": "1", "SQL_ECHO": "false", "JWT_SECRET_KEY": token_hex(32),
        "JWT_ALGORITHM": "HS256", "JWT_ACCESS_TOKEN_EXPIRE_HOURS": "1",
    }.items():
        monkeypatch.setenv(key, str(value))
    configure_geoserver(18599, run_id)
    monkeypatch.chdir(tmp_path)

    from config.db_config import AsyncSessionLocal, async_engine
    from inference_worker.worker import InferenceWorker
    from main import app
    from services.model.storage import get_model_asset_store
    from tests.benchmark.server.fixtures import SyntheticContainer, seed_accounts

    store = get_model_asset_store()
    worker = InferenceWorker(AsyncSessionLocal, store, SyntheticContainer(), tmp_path / "jobs", classifications)
    original_lifespan = app.router.lifespan_context

    async def prepare():
        try:
            originals = tuple(Path(value).resolve(strict=True) for value in config["originals"])
            accounts = await seed_accounts(AsyncSessionLocal, store, 2, tmp_path, originals)
            inputs = []
            for account in accounts:
                copied = await seed_history_assets(AsyncSessionLocal, account, config, artifacts, classifications)
                digests = [asset["sha256"] for asset in copied]
                if inputs:
                    assert digests == [asset["sha256"] for asset in inputs]
                else:
                    inputs = [{"name": source.name, "bytes": source.stat().st_size, "sha256": digest}
                              for source, digest in zip(originals, digests, strict=True)]
            # The two new period jobs remain queued so the authenticated progress route stays measurable.
            await seed_progress_inputs(AsyncSessionLocal, accounts[1], tmp_path)
            return accounts, inputs
        finally:
            await async_engine.dispose()

    accounts, inputs = asyncio.run(prepare())
    # Disposing the seeding engine swaps in the pool used by the actual Web server.
    pool = async_engine.sync_engine.pool
    with (output / "server.jsonl").open("x", encoding="utf-8", newline="\n") as stream:
        events = ServerEvents(run_id, stream)

        @asynccontextmanager
        async def lifespan(application):
            try:
                async with original_lifespan(application):
                    probe = asyncio.create_task(probe_loop(events, pool))
                    try:
                        yield
                    finally:
                        probe.cancel()
                        await asyncio.gather(probe, return_exceptions=True)
            finally:
                events.write("pool_before_disposal", checkedOut=pool.checkedout(), threads=active_count())
                await async_engine.dispose()

        monkeypatch.setattr(app.router, "lifespan_context", lifespan)
        upload = Path(config["originals"][0]).resolve(strict=True)
        measured = tag_browser_requests(
            events.wrap(observe_uploads(app, tmp_path, events, expected_bytes=upload.stat().st_size)), run_id, accounts,
        )
        with (observe_imagery(events, worker, pool), observe_upload_storage(events), observe_connections(events, pool),
              observe_slots(events) as limits,
              observe_host(config, output), loopback_server(measured) as origin):
            fixture = {key: config[key] for key in (
                "frontend", "dist", "port", "upload_date", "upload_resolution", "resource_python",
            )}
            fixture.update(accounts=accounts, apiOrigin=origin, runId=run_id, upload=str(upload))
            receipt = subprocess.run(["node", str(Path(__file__).with_name("heavy_task_browser.mjs")), str(output)],
                                     input=json.dumps(fixture), encoding="utf-8", timeout=900, check=False)

    browser = json.loads((output / "browser.json").read_text(encoding="utf-8"))
    rows = [json.loads(line) for line in (output / "server.jsonl").read_text(encoding="utf-8").splitlines()]
    windows = work_windows(rows, browser.get("idle"))
    queue_windows, slots = scheduler_summary(rows, limits)
    windows.update({stage: spans for stage, spans in queue_windows.items() if spans})
    summary = paired_summary(browser["samples"], windows, LIMITS_MS)
    downloads = verify_downloads(output, {"reopened.pdf": "变化检测结果报告", "history-retry.pdf": "变化检测结果报告"})
    merged = [{"sha256": row["sha256"], "bytes": row["bytes"]} for row in rows if row["event"] == "image_merge_finished"]
    frontend_index = Path(config["dist"]) / "index.html"
    (output / "summary.json").write_text(json.dumps({
        "windows": windows, "queries": summary, "downloads": downloads, "limits": limits, "slots": slots,
        "inputs": inputs, "merged": merged, "frontendDistIndexSha256": sha256(frontend_index.read_bytes()).hexdigest(),
        "versions": {key: config[key] for key in ("backend_revision", "frontend_revision")},
        "leftoverWriteTemps": len(list((tmp_path / "uploads").rglob("*.tmp"))),
    }, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    assert receipt.returncode == 0, f"浏览器操作失败，查看 {output / 'browser.json'}"
    assert all(item["status"] == "passed" for item in downloads.values())
    assert merged == [{key: inputs[0][key] for key in ("sha256", "bytes")}]
    assert any(row["event"] == "connection_returned" and row.get("business") == "reader" for row in rows)
    assert next(row["checkedOut"] for row in rows if row["event"] == "pool_before_disposal") == 0
