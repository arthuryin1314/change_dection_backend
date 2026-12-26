from tests.benchmark.heavy_task_summary import paired_summary, scheduler_summary, work_windows


def test_paired_summary_counts_requests_started_during_real_heavy_work_until_they_finish():
    samples = [
        {"kind": "history", "started": 10, "finished": 30, "status": 200},
        {"kind": "history", "started": 150, "finished": 200, "status": 200},
        {"kind": "history", "started": 198, "finished": 258, "status": 200},
        {"kind": "history", "started": 201, "finished": 205, "status": 200},
        {"kind": "history", "started": 299, "finished": 302, "status": 200},
        {"kind": "history", "started": 310, "finished": 341, "status": 500},
    ]
    summary = paired_summary(samples, {"idle": [(0, 99)], "report": [(100, 201), (301, 400)]}, {"history": 1000})
    assert summary["history"]["idle"]["p95Ms"] == 20
    assert summary["history"]["report"] == {
        "samples": 3, "failures": 1, "overLimit": 0, "medianMs": 55, "p95Ms": 60, "maxMs": 60, "p95DeltaMs": 40,
        "passed": False,
    }


def test_paired_summary_limits_nearest_rank_and_reports_missing_samples():
    samples = [{"kind": "progress", "started": i * 100, "finished": i * 100 + 30, "status": 202} for i in range(20)]
    samples.extend([
        {"kind": "progress", "started": 2100, "finished": 2141, "status": 202},
        {"kind": "progress", "started": 2150, "finished": 3290, "status": 202},
    ])
    phases = {"idle": [(0, 1999)], "upload": [(2000, 3500)], "merge": [(3600, 4100)]}
    progress = paired_summary(samples, phases, {"progress": 1000})["progress"]
    assert progress["upload"]["overLimit"] == 1
    assert progress["upload"]["p95DeltaMs"] == 1110
    assert not progress["upload"]["passed"]
    assert progress["merge"]["p95Ms"] is None
    assert not progress["merge"]["passed"]


def test_scheduler_summary_distinguishes_waiting_cancellation_and_slot_return():
    trace = [("requested", "a", 10), ("acquired", "a", 11), ("requested", "b", 15),
             ("requested", "c", 20), ("released", "c", 25), ("released", "a", 30),
             ("acquired", "b", 31), ("released", "b", 41)]
    events = [{"event": f"slot_{stage}", "requestId": request, "serverEpochMs": time, "resource": "cpu"}
              for stage, request, time in trace]
    queues, stats = scheduler_summary(events, {"cpu": 1})
    assert queues == {"cpu-wait": [(20, 25), (15, 31)]}
    assert stats == {"cpu": {"requested": 3, "queued": 2, "cancelledBeforeAcquisition": 1,
                             "peakRunning": 1, "requestsAtEnd": 0, "runningAtEnd": 0, "maxWaitMs": 16}}


def test_work_windows_include_inter_chunk_transfer_time_and_exclude_report_queue():
    trace = [("chunk", "first", "request_received", 10), ("chunk", "first", "response_sent", 20),
             ("chunk", "last", "request_received", 35), ("chunk", "last", "response_sent", 60),
             ("report", "third", "slot_requested", 61), ("report", "third", "slot_acquired", 91),
             ("report", "third", "slot_released", 140)]
    events = [{"business": business, "event": event, "requestId": request, "serverEpochMs": at}
              for business, request, event, at in trace]
    assert work_windows(events, (1, 5)) == {
        "idle": [(1, 5)], "upload": [(10, 60)], "report": [(91, 140)], "merge": [],
    }
