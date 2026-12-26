"""Compare #69 light operations by the heavy work active at dispatch."""

from math import ceil
from statistics import median


def work_windows(rows, idle):
    reports = {}
    report_slots = {}
    merges = {}
    chunks = {}
    for row in rows:
        name = row["event"]
        business = row.get("business")
        if business == "report" and name.startswith("classification_pdf_"):
            target = reports
        elif business == "report" and name in {"slot_acquired", "slot_released"}:
            target = report_slots
        elif business == "merge" and name in {"image_merge_started", "image_merge_finished"}:
            target = merges
        elif business == "chunk" and name in {"request_received", "response_sent"}:
            target = chunks
        else:
            continue
        target.setdefault(row["requestId"], []).append(row["serverEpochMs"])

    report_spans = ({key: times for key, times in report_slots.items() if len(times) == 2}
                    | {key: times for key, times in reports.items() if len(times) >= 2})
    # Upload is the transfer batch, including the interval between consecutive chunk requests.
    chunk_times = [at for times in chunks.values() for at in times]
    return {
        "idle": [idle] if idle else [],
        "report": [(min(times), max(times)) for times in report_spans.values() if len(times) >= 2],
        "upload": [(min(chunk_times), max(chunk_times))] if len(chunk_times) >= 2 else [],
        "merge": [(min(times), max(times)) for times in merges.values() if len(times) == 2],
    }


def scheduler_summary(rows, limits):
    queue_windows, summary = {}, {}
    for resource, limit in limits.items():
        running = set()
        waiting = {}
        windows = queue_windows[f"{resource}-wait"] = []
        requested = queued = cancelled = peak = 0
        for row in rows:
            if row.get("resource") != resource:
                continue
            key, at = row["requestId"], row["serverEpochMs"]
            match row["event"]:
                case "slot_requested":
                    requested += 1
                    already_full = len(running) >= limit or any(blocked for _, blocked in waiting.values())
                    queued += already_full
                    waiting[key] = at, already_full
                case "slot_acquired":
                    started, blocked = waiting.pop(key)
                    if blocked:
                        windows.append((started, at))
                    running.add(key)
                    peak = max(peak, len(running))
                case "slot_released":
                    if key in waiting:
                        started, blocked = waiting.pop(key)
                        cancelled += 1
                        if blocked:
                            windows.append((started, at))
                    else:
                        running.remove(key)
        summary[resource] = {
            "requested": requested, "queued": queued, "cancelledBeforeAcquisition": cancelled, "peakRunning": peak,
            "requestsAtEnd": len(waiting), "runningAtEnd": len(running),
            "maxWaitMs": max((end - start for start, end in windows), default=None),
        }
    return queue_windows, summary


def paired_summary(samples, windows, limits_ms):
    summary = {}
    for kind, limit in limits_ms.items():
        phases = summary[kind] = {}
        expected = 202 if kind in {"progress", "progress-page"} else 200
        for phase, spans in windows.items():
            selected = [sample for sample in samples if sample["kind"] == kind and any(
                start <= sample["started"] < end for start, end in spans
            )]
            durations = sorted(sample["finished"] - sample["started"] for sample in selected
                               if sample.get("status") == expected and not sample.get("failure"))
            failures = len(selected) - len(durations)
            over_limit = sum(value > limit for value in durations)
            p95 = durations[ceil(0.95 * len(durations)) - 1] if durations else None
            baseline = phases["idle"]["p95Ms"] if phase != "idle" else p95
            delta = p95 - baseline if baseline is not None and p95 is not None else None
            phases[phase] = {
                "samples": len(selected), "failures": failures, "overLimit": over_limit,
                "medianMs": median(durations) if durations else None, "p95Ms": p95,
                "maxMs": durations[-1] if durations else None, "p95DeltaMs": delta,
                "passed": bool(durations) and not failures and not over_limit and delta is not None and delta <= 200,
            }
    return summary
