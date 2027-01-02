"""Opt-in D06 replay. Run with the disposable PostgreSQL verifier."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from datetime import datetime, timezone
from hashlib import file_digest
from importlib.metadata import version
import json
from math import ceil
import os
import platform
from time import perf_counter
from zipfile import ZipFile

import httpx
import pytest

from tests.benchmark.d06_workload import TRANSFER_HEADER, ZipWorkload, sample_contention, timed_query
from tests.benchmark.measurements import CHANGE_ZIP_PATH, ZIP_CONCURRENCY, milliseconds, sample_zip_download, sample_zip_round
from tests.benchmark.performance_baseline import (
    HTTP_TIMEOUT, REPEATS, ROOT, WARMUPS, benchmark_server, history_sample, login, version_metadata,
)
from tests.benchmark.performance_baseline import scratch as scratch_fixture
from tests.benchmark.seed import HISTORY_GROUPS, HISTORY_ROWS, REVISIONS


REPRODUCE = "python scripts/verify_torch_free_backend.py --level postgres tests/benchmark/d06_history_zip.py -q -s"
CONTENTION_REPEATS = 2
scratch = scratch_fixture


def cold_zip(owner, workload, request_id, result_id, entry):
    source = f"/api/change-results/{request_id}" if entry == "current" else f"/api/change-results/history/{result_id}"
    selected = owner.get(source)
    selected.raise_for_status()
    assert selected.json()["data"]["result_id"] == result_id
    before = timed_query(owner, "/api/users/info")
    timing = workload.timings[result_id]
    start = perf_counter()
    with ThreadPoolExecutor(max_workers=1) as threads:
        packaged = threads.submit(sample_zip_round, owner, str(result_id))
        during = None
        if timing.archive_started.wait(15):
            during = timed_query(owner, "/api/users/info")
        batch = packaged.result()
    legacy = []
    if batch["failure"] is None:
        with ThreadPoolExecutor(max_workers=ZIP_CONCURRENCY) as threads:
            legacy = list(threads.map(lambda _: sample_zip_download(
                owner, f"{source}/download.zip", batch["size_bytes"], direct=True,
            ), range(ZIP_CONCURRENCY)))
    segments = None
    if timing.preparation_end:
        segments = {
            "prepare_start_offset_ms": milliseconds(timing.preparation_start - start),
            "compression_start_offset_ms": milliseconds(timing.compression_start - start),
            "compression_end_offset_ms": milliseconds(timing.compression_end - start),
            "compression_ms": milliseconds(timing.compression_end - timing.compression_start),
            "prepare_ms": milliseconds(timing.preparation_end - timing.preparation_start),
        }
    for probe in (before, during):
        if probe is None:
            continue
        begin, end = probe.pop("start"), probe.pop("end")
        probe.update(start_offset_ms=milliseconds(begin - start), end_offset_ms=milliseconds(end - start),
                     response_ms=milliseconds(end - begin), within_compression=timing.compression_start <= begin <= end <= timing.compression_end)
    return {"source_http_status": selected.status_code, "segments": segments, "idle_info": before,
            "compression_info": during, "legacy_downloads": legacy, **batch}


def percentiles(samples):
    latencies = sorted(sample["latency_ms"] for sample in samples if sample["failure"] is None)
    return {"samples": len(samples), "failures": len(samples) - len(latencies),
            "p95_ms": latencies[ceil(len(latencies) * 0.95) - 1] if latencies else None,
            "max_ms": latencies[-1] if latencies else None}


def validate_contention(batch):
    summaries = {}
    for query in ("history-20", "history-100", "comparison-progress"):
        quiet = percentiles([row for row in batch["idle"] if row["query"] == query])
        active = [row for row in batch["busy"] if row["query"] == query]
        phases = {
            "whole_workload": active,
            "compression": [row for row in active if row["during_compression"]],
            "two_downloads": [row for row in active if row["download_streams"] == 2],
            "compression_and_two_downloads": [
                row for row in active if row["during_compression"] and row["download_streams"] == 2
            ],
        }
        comparisons = {}
        for phase, rows in phases.items():
            stats = percentiles(rows)
            delta = (round(stats["p95_ms"] - quiet["p95_ms"], 3)
                     if stats["p95_ms"] is not None and quiet["p95_ms"] is not None else None)
            comparisons[phase] = {**stats, "p95_increase_ms": delta, "pass": bool(
                delta is not None and delta <= 200 and quiet["failures"] == stats["failures"] == 0
                and max(quiet["max_ms"], stats["max_ms"]) <= 1000
            )}
        summaries[query] = {"idle": quiet, "busy": comparisons}
    return summaries


def verify_package(owner, other, result_id, request_id, cached, source_manifest, scratch):
    export_id = cached["submissions"][0]["export_id"]
    detail = f"{CHANGE_ZIP_PATH}/{export_id}"
    before = owner.get(detail).json()["data"]
    foreign = {
        "current_zip": other.get(f"/api/change-results/{request_id}/download.zip").status_code,
        "history_zip": other.get(f"/api/change-results/history/{result_id}/download.zip").status_code,
        "lookup": other.get(CHANGE_ZIP_PATH, params={"result_id": result_id}).status_code,
        "detail": other.get(detail).status_code,
        "grant": other.post(f"{detail}/download").status_code,
        "submit": other.post(CHANGE_ZIP_PATH, json={"result_id": str(result_id)}).status_code,
    }
    interrupted = owner.post(f"{detail}/download")
    interrupted.raise_for_status()
    with owner.stream("GET", interrupted.json()["data"]["url"]) as response:
        response.raise_for_status()
        partial = len(next(response.iter_bytes(chunk_size=100)))
    destination = scratch / "reacquired.zip"
    download = sample_zip_download(owner, f"{detail}/download", before["size_bytes"], destination=destination)
    members = {}
    if download["failure"] is None:
        with ZipFile(destination) as archive:
            for item in archive.infolist():
                with archive.open(item) as source:
                    members[item.filename] = {"bytes": item.file_size, "sha256": file_digest(source, "sha256").hexdigest()}
    reused = owner.post(CHANGE_ZIP_PATH, json={"result_id": str(result_id)})
    reused.raise_for_status()
    item = reused.json()["data"]
    receipt_path = scratch / "change-zip-exports" / str(export_id) / "receipt.json"
    receipt = json.loads(receipt_path.read_text(encoding="utf-8"))
    retention = datetime.fromisoformat(before["expires_at"]) - datetime.fromisoformat(receipt["generated_at"])
    return {
        "foreign_http_status": foreign, "interrupted_after_bytes": partial, "download": download,
        "members": members, "matches_source": members == source_manifest,
        "retention_hours": retention.total_seconds() / 3600,
        "same_archive": item["id"] == export_id and reused.status_code == 200 and not item["created"],
        "expiry_unchanged": item["expires_at"] == before["expires_at"],
    }


@pytest.mark.postgres
@pytest.mark.usefixtures("isolated_postgres")
def test_collect_d06_history_zip(monkeypatch, scratch):
    count = WARMUPS + REPEATS
    owners = ("same-version",) * (2 * count - 1 + CONTENTION_REPEATS) + ("mixed-versions",) * (1 + CONTENTION_REPEATS)
    workload = ZipWorkload()
    workload.observe_compression(monkeypatch)
    history = []
    cold = []
    with benchmark_server(monkeypatch, scratch, additional_change_owners=owners, wrap=workload.wrap) as environment:
        base_url, password, observer, fixture = environment
        with ExitStack() as stack:
            clients = {}
            throttled = {}
            for group, phone in HISTORY_GROUPS.items():
                headers = login(base_url, phone, password)
                clients[group] = stack.enter_context(httpx.Client(
                    base_url=base_url, headers=headers, trust_env=False, timeout=HTTP_TIMEOUT,
                ))
                throttled[group] = stack.enter_context(httpx.Client(
                    base_url=base_url, headers={**headers, TRANSFER_HEADER: "1"}, trust_env=False, timeout=HTTP_TIMEOUT,
                ))

            for group, client in clients.items():
                revisions = [REVISIONS[0]] if group == "same-version" else list(REVISIONS)
                for size in (20, 100):
                    for index in range(count):
                        measure = history_sample(client, observer, size, "d06-idle", revisions)
                        history.append({"group": group, "page": 1, "page_size": size, "iteration": index + 1,
                                        "warmup": index < WARMUPS, **measure})

            owner, other = clients.values()
            comparisons = fixture["comparisons"]
            for entry, cases in (("current", comparisons[:count]), ("history", comparisons[count:2 * count])):
                for index, (request_id, result_id) in enumerate(cases):
                    sample = cold_zip(owner, workload, request_id, result_id, entry)
                    cold.append({"entry": entry, "iteration": index + 1, "warmup": index < WARMUPS, **sample})

            request_id, result_id = comparisons[0]
            cached = cold[0]
            reuse = [sample_zip_round(owner, str(result_id)) for _ in range(REPEATS)]
            package = verify_package(owner, other, result_id, request_id, cached, fixture["zip_sample"]["files"], scratch)
            same_new = comparisons[2 * count:2 * count + CONTENTION_REPEATS]
            mixed_cached, *mixed_new = comparisons[2 * count + CONTENTION_REPEATS:]
            mixed_package = sample_zip_round(other, str(mixed_cached[1]))
            contention = []
            for index, (same, mixed) in enumerate(zip(same_new, mixed_new, strict=True), start=1):
                mixed_reader = sample_contention(workload, throttled["same-version"], owner, other, observer, "mixed-versions",
                                                 mixed_cached[0], same[1], cached)
                same_reader = sample_contention(workload, throttled["mixed-versions"], other, owner, observer, "same-version",
                                                request_id, mixed[1], mixed_package)
                contention.extend(({"iteration": index, **mixed_reader}, {"iteration": index, **same_reader}))

    timestamp = datetime.now(timezone.utc)
    directory = ROOT / "evidence" / "ticket-105"
    directory.mkdir(parents=True, exist_ok=True)
    output = directory / f"d06-{timestamp.strftime('%Y%m%dT%H%M%S%fZ')}.json"
    summaries = {
        group: validate_contention({
            phase: [sample for run in contention if run["group"] == group for sample in run[phase]]
            for phase in ("idle", "busy")
        })
        for group in HISTORY_GROUPS
    }
    report = {
        "run_utc": timestamp.isoformat(), "version": version_metadata(), "reproduction_command": REPRODUCE,
        "warmups_per_case": WARMUPS, "repeats_per_case": REPEATS, "http_timeout_seconds": HTTP_TIMEOUT,
        "environment": {"system": platform.platform(), "logical_cpus": os.cpu_count(), "python": platform.python_version(),
                        "packages": {name: version(name) for name in ("asyncpg", "fastapi", "httpx", "numpy", "pillow", "rasterio", "sqlalchemy", "uvicorn")},
                        "postgres": fixture["postgres_version"], "postgis": fixture["postgis_version"],
                        "app_workers": 1, "transport": "loopback HTTP", "database": "disposable PostgreSQL/PostGIS"},
        "history_rows_per_owner": HISTORY_ROWS, "history": history, "source_sample": fixture["zip_sample"],
        "zip_concurrency": ZIP_CONCURRENCY, "cold_zip": cold, "reuse_zip": reuse, "package": package,
        "contention_download_preparation": mixed_package,
        "contention_repeats_per_group": CONTENTION_REPEATS, "contention": contention, "contention_summary": summaries,
    }
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"D06 性能证据：{output.relative_to(ROOT).as_posix()}", flush=True)

    assert all(not row["failure"] and row["sql_statements"] > 0 and row["model_statements"] <= 2
               and row["response_ms"] <= 1000 for row in history)
    new = [*cold, mixed_package, *(run["new_zip"] for run in contention)]
    for batches, operations_created in ((new, 1), (reuse, 0)):
        for item in batches:
            assert item["failure"] is None and len(item["downloads"]) == ZIP_CONCURRENCY
            assert all(download["failure"] is None for download in item["downloads"])
            assert sum(submission["created"] for submission in item["submissions"]) == operations_created
    assert all(item["segments"] and item["compression_info"] and item["compression_info"]["within_compression"]
               and len(item["legacy_downloads"]) == ZIP_CONCURRENCY and not item["idle_info"]["failure"]
               and not item["compression_info"]["failure"] and all(not download["failure"] for download in item["legacy_downloads"])
               for item in cold)
    assert set(package["foreign_http_status"].values()) == {404}
    assert package["matches_source"] and package["same_archive"] and package["expiry_unchanged"]
    assert package["retention_hours"] == 24 and package["interrupted_after_bytes"] == 100
    assert all(not download["failure"] for run in contention for download in run["downloads"])
    assert all(phase["pass"] for group in summaries.values() for query in group.values() for phase in query["busy"].values())
