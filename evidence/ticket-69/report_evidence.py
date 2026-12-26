"""Summarize the raw browser and host observations from one or more named #69 runs."""

import argparse
import csv
from datetime import datetime
from hashlib import sha256
import json
from math import ceil
from pathlib import Path
from zipfile import ZIP_DEFLATED, ZipFile


def load_lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def timings(values):
    ordered = sorted(values)
    if not ordered:
        return {"samples": 0}
    return {"samples": len(ordered), "p95": round(ordered[ceil(len(ordered) * .95) - 1], 3),
            "max": round(ordered[-1], 3)}


def sustained_ms(samples, key, time_key):
    start = longest = 0
    for sample in samples:
        current = sample[time_key]
        if sample.get(key, 0) < 95:
            start = 0
        else:
            start = start or current
            longest = max(longest, current - start)
    return round(longest, 3)


def driver_saturation(samples, inside):
    continuous = {}
    first_detected = {}
    count = 0
    for sample in samples:
        at, interval = sample["sampleMs"], sample["intervalMs"]
        if not inside(at) or not inside(at - interval):
            continuous = {}
            continue
        count += 1
        hot = set(sample["hotProcesses"])
        if sample["hostCpuPercent"] >= 95:
            hot.add("host")
        continuous = {key: continuous.get(key, at - interval) for key in hot}
        for key in hot:
            if at - continuous[key] >= 1000:
                first_detected.setdefault("host_cpu" if key == "host" else "process_cpu", at)
    return {"fullyInPhase": count, "flags": sorted(first_detected), "firstDetectedEpochMs": first_detected}


def render_counts(events):
    return {account: {
        "requestsReceived": sum(row["event"] == "request_received" and row.get("account") == account for row in events),
        "rendersStarted": sum(row["event"] == "classification_render_started" and row.get("account") == account
                              for row in events),
        "rendersSucceeded": sum(row["event"] == "classification_render_finished" and row.get("account") == account
                                and row["succeeded"] for row in events),
    } for account in ("u001", "u002")}


def summarize(directory, gpu_timezone):
    summary = json.loads((directory / "summary.json").read_text(encoding="utf-8"))
    browser = json.loads((directory / "browser.json").read_text(encoding="utf-8"))
    resources = load_lines(directory / "resources.jsonl")
    events = load_lines(directory / "server.jsonl")
    gpu = []
    if (directory / "gpu.csv").is_file():
        with (directory / "gpu.csv").open(newline="", encoding="utf-8") as stream:
            for when, used, total, utilization in csv.reader(stream):
                if used.strip().isdigit():
                    time = datetime.strptime(when, "%Y/%m/%d %H:%M:%S.%f").replace(tzinfo=gpu_timezone)
                    gpu.append({"sampleMs": time.timestamp() * 1000,
                                "usedMiB": int(used), "totalMiB": int(total), "utilization": int(utilization)})
    loop = [row for row in events if row["event"] == "loop_sample"]
    holds = [row for row in events if row["event"] == "connection_returned"]
    exit_pool = next(row for row in events if row["event"] == "pool_before_disposal")
    browser_resource = browser.get("driverResources", {})
    chunk_responses = [row for row in events if row["event"] == "response_sent" and row.get("business") == "chunk"]
    render_events = [row for row in events if row.get("path", "").startswith("/api/identification-results/")
                     and row["path"].endswith("/render") and row.get("method") == "GET"]
    receipts = {
        "chunksSucceeded": sum(row["httpStatus"] == 200 for row in chunk_responses),
        "chunksFailed": sum(row["httpStatus"] != 200 for row in chunk_responses),
        "published": sum(row["event"] == "map_publish_finished" for row in events),
        "reportLayoutMs": timings(row["seconds"] * 1000 for row in events
                                  if row["event"] == "classification_pdf_layout_finished"),
    }

    progress_ids = {row["requestId"] for row in browser["samples"] if row["kind"] == "progress" and "requestId" in row}
    api_paths = {"history": {"/api/change-results/history/unified"},
                 "progress": {f"/api/change-results/{result}" for result in progress_ids}}
    received = {row["requestId"]: row for row in events if row["event"] == "request_received" and row["account"] == "u002"}
    responses = [row for row in events if row["event"] == "response_sent" and row["requestId"] in received]

    observations = {}
    for phase, windows in summary["windows"].items():
        def inside(at):
            return any(start <= at < stop for start, stop in windows)

        window_samples = [row for row in resources if inside(row["sampleMs"])]
        window_loop = [row for row in loop if inside(row["serverEpochMs"])]
        delayed = [row for row in loop if row["delayMs"] and any(
            row["serverEpochMs"] - row["delayMs"] < stop <= row["serverEpochMs"] for _, stop in windows
        ) and row not in window_loop]
        window_gpu = [row for row in gpu if inside(row["sampleMs"])]
        observation = observations[phase] = {
            "loopDelayMs": timings(row["delayMs"] for row in window_loop + delayed),
            "loopSamplesRecordedAfterPhase": len(delayed),
            "sqlConnectionsPeakCheckedOut": max((row["checkedOut"] for row in window_loop), default=None),
            "serverPythonThreadsPeak": max((row["threads"] for row in window_loop), default=None),
            "gpuPeakMiB": max((row["usedMiB"] for row in window_gpu), default=None),
            "gpuSamples": len(window_gpu),
            "driverSaturation": driver_saturation(browser_resource.get("samples", []), inside),
            "renderByAccount": render_counts([row for row in render_events if inside(row["serverEpochMs"])]),
        }
        if window_samples:
            first, last = window_samples[0], window_samples[-1]
            observation.update({
                "samples": len(window_samples), "memoryPeakBackendRssBytes": max(row["backendRssBytes"] for row in window_samples),
                "hostMinAvailableBytes": min(row["hostAvailableBytes"] for row in window_samples),
                "hostCpuMaxPercent": max(row["hostCpuPercent"] for row in window_samples),
                "backendCpuMaxPercentOfOneCore": max(row["backendCpuPercent"] for row in window_samples),
                "hostDiskDeltaReadBytes": last["hostDiskBytesRead"] - first["hostDiskBytesRead"],
                "hostDiskDeltaWrittenBytes": last["hostDiskBytesWritten"] - first["hostDiskBytesWritten"],
            })
        observation["serverHttpMs"] = {
            kind: timings(row["serverEpochMs"] - received[row["requestId"]]["serverEpochMs"] for row in responses
                          if row["path"] in paths and inside(received[row["requestId"]]["serverEpochMs"]))
            for kind, paths in api_paths.items()
        }

    acquired = {row["requestId"]: row["serverEpochMs"] for row in events if row["event"] == "slot_acquired"}
    requested = {row["requestId"]: row["serverEpochMs"] for row in events if row["event"] == "slot_requested"}
    hold_overlap = []
    for row in holds:
        request_id = row.get("requestId")
        if request_id in acquired and row.get("business") in {"report", "chunk", "merge"}:
            queue_from, queue_to = requested[request_id], acquired[request_id]
            returned = row["serverEpochMs"]
            overlap = min(queue_to, returned) - max(queue_from, returned - row["holdMs"])
            if overlap > 1:  # UTC timestamps, with 1 ms measurement granularity on this host.
                hold_overlap.append({"business": row["business"], "overlapMs": round(overlap, 3)})

    return summary | {
        "browser": browser["browser"], "driverSha256": browser.get("driverSha256"),
        "browserFailures": browser["failures"], "verifiedOperations": browser["operations"], "receipts": receipts,
        "browserQueueText": [row for row in browser["display"] if "排队" in row["text"] or "等待服务器空闲" in row["text"]],
        "driverResources": {key: browser_resource[key] for key in ("complete", "saturated", "flags") if key in browser_resource},
        "maxSustainedCpuMsAt95Percent": {"host": sustained_ms(resources, "hostCpuPercent", "sampleMs"),
                                        "backendCpuOfOneCore": sustained_ms(resources, "backendCpuPercent", "sampleMs")},
        "connectionsHeldMs": {business: timings(row["holdMs"] for row in holds if row.get("business") == business)
                              for business in ("report", "chunk", "merge", "reader")},
        "connectionsHeldOverQueue": hold_overlap, "connectionsCheckedOutAtStop": exit_pool["checkedOut"],
        "renderByAccount": render_counts(render_events), "resourcesByPhase": observations,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("rounds", nargs="+")
    parser.add_argument("--runs-dir", type=Path, default=Path.cwd(), help="Directory containing the round folders")
    parser.add_argument("--gpu-utc-offset", help="Recording machine's UTC offset, for example -08:00")
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    parent = args.runs_dir.resolve()
    gpu_timezone = datetime.strptime(args.gpu_utc_offset, "%z").tzinfo if args.gpu_utc_offset else None
    summaries = {name: summarize(parent / name, gpu_timezone) for name in args.rounds}
    if args.evidence is None:
        print(json.dumps(summaries, indent=2, ensure_ascii=False))
        return
    target = args.evidence.resolve()
    target.mkdir(exist_ok=True)
    raw = target / "two-account-raw.zip"
    with ZipFile(raw, "w", compression=ZIP_DEFLATED) as bundle:
        for name in args.rounds:
            for file in ("browser.json", "server.jsonl", "resources.jsonl", "gpu.csv", "summary.json"):
                source = parent / name / file
                if source.is_file():
                    bundle.write(source, f"{name}/{file}")
    with ZipFile(raw) as bundle:
        assert bundle.testzip() is None
    (target / "two-account-measurements.json").write_text(json.dumps({"rounds": summaries,
        "rawZipSHA256": sha256(raw.read_bytes()).hexdigest()}, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
