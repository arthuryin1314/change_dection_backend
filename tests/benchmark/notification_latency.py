"""Opt-in two-account notification sampling during existing full-raster PDF generation."""

from argparse import ArgumentParser
import asyncio
from contextlib import asynccontextmanager
import json
from math import ceil
import os
from pathlib import Path
import subprocess
from typing import Any
from uuid import uuid4

from tests.benchmark.imagery_browser import observe_imagery
from tests.benchmark.imagery_history_fixtures import seed_history_assets
from tests.benchmark.performance_baseline import ROOT, loopback_server
from tests.benchmark.server.events import ServerEvents
from tests.benchmark.server.fixtures import SyntheticContainer, seed_accounts
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


async def seed_inbox(sessions, account):
    from models.system_models import SystemModelVersion
    from models.users import User
    from services.notifications.operations import finish_operation, register_operation

    async with sessions.begin() as db:
        user = await db.get(User, account["id"])
        user.is_admin = True
        versions = [
            SystemModelVersion(
                model_id=account["modelId"], version=f"100.0.{index}", status="VALIDATION_FAILED",
                framework="test", input_description="list target", code_config_sha256="a" * 64,
                weight_sha256="b" * 64,
            )
            for index in range(100)
        ]
        db.add_all(versions)
        await db.flush()
        for version in versions:
            operation = await register_operation(db, operation_type="model_validation", initiator_id=user.id)
            assert await finish_operation(
                db, operation_type="model_validation", operation_id=operation,
                outcome="failed", title=f"通知性能样本 {version.version} 验证失败",
                reason="隔离样本", target_id=version.id,
            )


def summarize(report, events):
    pdf = report["report"]
    pdf_events = [row for row in events if row.get("requestId") == pdf["requestId"]]
    starts = [row["serverMonotonicNs"] for row in pdf_events if row["event"] == "classification_pdf_original_read_started"]
    finishes = [row["serverMonotonicNs"] for row in pdf_events if row["event"] == "classification_pdf_layout_finished" and row.get("succeeded")]
    pdf_complete = (
        pdf.get("status") == 200 and pdf.get("magic") == "%PDF" and pdf.get("contentType") == "application/pdf"
        and bool(starts) and len(finishes) == 1 and finishes[0] > min(starts)
    )
    window = [min(starts), finishes[0]] if pdf_complete else None
    requests = {row["requestId"]: row for row in events if row["event"] == "request_received"}
    responses = {row["requestId"]: row for row in events if row["event"] == "response_sent"}
    report["pdfStageWindowNs"] = window
    report["pdfStageMs"] = (window[1] - window[0]) / 1_000_000 if window else None
    for sample in report["samples"]:
        received = requests.get(sample["requestId"])
        sent = responses.get(sample["requestId"])
        if not received or not sent or sent["httpStatus"] != sample["status"]:
            sample["failure"] = sample["failure"] or "missing_or_unmatched_server_trace"
            continue
        sample["serverMs"] = (sent["serverMonotonicNs"] - received["serverMonotonicNs"]) / 1_000_000
        sample["duringPdf"] = bool(window and window[0] <= received["serverMonotonicNs"] <= window[1])
    return pdf_complete, summarize_probes(report)


def summarize_probes(report):
    summaries = {}
    for name in ("unread", "list20", "list100"):
        result: dict[str, Any] = {}
        for phase in ("normal", "heavy"):
            samples = [row for row in report["samples"] if row["name"] == name and row["phase"] == phase]
            elapsed = sorted(row["elapsedMs"] for row in samples)
            valid = len(samples) == report["sampleCount"] and all(
                not row["failure"] and (phase == "normal" or row["duringPdf"])
                for row in samples
            )
            result[phase] = {
                "count": len(elapsed), "valid": valid,
                "p95Ms": elapsed[ceil(0.95 * len(elapsed)) - 1] if elapsed else None,
                "maxMs": elapsed[-1] if elapsed else None,
            }
        normal, heavy = result["normal"], result["heavy"]
        if normal["valid"] and heavy["valid"]:
            result["p95IncreaseMs"] = heavy["p95Ms"] - normal["p95Ms"]
            result["withinBudget"] = max(normal["maxMs"], heavy["maxMs"]) <= 1000 and result["p95IncreaseMs"] <= 200
        summaries[name] = result
    return summaries


def assess(report, event_path):
    events = [json.loads(line) for line in event_path.read_text(encoding="utf-8").splitlines()]
    pdf_complete, summary = summarize(report, events)
    resources = report["resources"]
    flags = {role: group["flags"] for role, group in resources.items()}
    host_flags = {"host_cpu", "host_memory_reserve"}
    valid = (
        pdf_complete and all(group["complete"] for group in resources.values())
        and not resources["driver"]["saturated"] and not host_flags.intersection(flags["server"])
        and all(item["normal"]["valid"] and item["heavy"]["valid"] for item in summary.values())
    )
    within_budget = all(item.get("withinBudget") for item in summary.values())
    report.update(
        pdfComplete=pdf_complete,
        summary=summary,
        assessment={
            "status": ("passed" if within_budget else "failed") if valid else "unverified",
            "resourceFlags": flags,
        },
    )
    return {key: report[key] for key in ("runId", "pdfComplete", "pdfStageMs", "summary", "assessment")}


def test_collect_notification_latency(monkeypatch, tmp_path):
    config = json.loads(Path(os.environ["TICKET67_PDF_FIXTURE"]).read_text(encoding="utf-8-sig"))
    config["pair"] = json.loads(Path(config["pair_evidence"]).read_text(encoding="utf-8"))
    output = Path(os.environ["TICKET67_LATENCY_OUTPUT"]).resolve()
    output.mkdir(parents=True, exist_ok=False)
    artifacts, classifications = tmp_path / "artifacts", tmp_path / "classifications"
    for key, directory in (
        ("CHANGE_RESULT_ARTIFACT_DIR", artifacts),
        ("CLASSIFICATION_RESULT_DIR", classifications),
        ("CHANGE_INPUT_SNAPSHOT_DIR", tmp_path / "snapshots"),
        ("MODEL_ASSET_DIR", tmp_path / "models"),
    ):
        monkeypatch.setenv(key, str(directory))

    from config.db_config import AsyncSessionLocal, async_engine
    from inference_worker.worker import InferenceWorker
    from main import app
    from services.change import orchestration
    from services.model.storage import get_model_asset_store

    store = get_model_asset_store()
    worker = InferenceWorker(AsyncSessionLocal, store, SyntheticContainer(), tmp_path / "jobs", classifications)
    original_lifespan = app.router.lifespan_context

    async def prepare():
        try:
            originals = tuple(Path(name).resolve() for name in config["originals"])
            accounts = await seed_accounts(AsyncSessionLocal, store, 2, tmp_path, originals)
            succeeded_values = orchestration._succeeded_values

            def restore_history_values(resolved, matrix, metadata, now):
                # #59 predates splitting matrix values from stored artifacts.
                return succeeded_values(resolved, matrix, now) | {"artifact_metadata": metadata}

            with monkeypatch.context() as seed_patch:
                seed_patch.setattr(orchestration, "_succeeded_values", restore_history_values)
                snapshots = await seed_history_assets(AsyncSessionLocal, accounts[0], config, artifacts, classifications)
            await seed_inbox(AsyncSessionLocal, accounts[1])
            return accounts, snapshots
        finally:
            await async_engine.dispose()

    @asynccontextmanager
    async def lifespan(application):
        try:
            async with original_lifespan(application):
                yield
        finally:
            await async_engine.dispose()

    accounts, snapshots = asyncio.run(prepare())
    monkeypatch.setattr(app.router, "lifespan_context", lifespan)
    monkeypatch.chdir(tmp_path)
    run_id = uuid4().hex
    event_file = output / "server.jsonl"
    with event_file.open("x", encoding="utf-8", newline="\n") as stream:
        events = ServerEvents(run_id, stream)
        with observe_imagery(events, worker, async_engine.sync_engine.pool), loopback_server(events.wrap(app)) as origin:
            process = subprocess.run(
                ["node", str(ROOT / "tests/benchmark/notification_driver.mjs")],
                input=json.dumps({
                    "origin": origin, "runId": run_id, "accounts": accounts,
                    "samplePython": config["resource_python"], "serverPid": os.getpid(),
                }),
                encoding="utf-8", capture_output=True, check=True,
            )
    report = json.loads(process.stdout)
    assessment = assess(report, event_file)
    report.update(
        fullImages=[
            {"sha256": snapshot["sha256"], "bytes": Path(snapshot["path"]).stat().st_size}
            for snapshot in snapshots
        ],
    )
    (output / "measurements.json").write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(assessment, ensure_ascii=False))
    assert report["assessment"]["status"] == "passed"


if __name__ == "__main__":
    parser = ArgumentParser(description="Re-evaluate captured notification measurements without starting services.")
    parser.add_argument("directory", type=Path)
    arguments = parser.parse_args()
    captured = json.loads((arguments.directory / "measurements.json").read_text(encoding="utf-8"))
    outcome = assess(captured, arguments.directory / "server.jsonl")
    print(json.dumps(outcome, ensure_ascii=False, indent=2))
    raise SystemExit(0 if outcome["assessment"]["status"] == "passed" else 1)
