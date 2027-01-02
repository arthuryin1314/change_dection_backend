"""Measure observed overlap between the real ZIP worker, transfers and ordinary requests."""

import asyncio
from collections import defaultdict
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from threading import Event, Lock
from time import perf_counter, sleep

import httpx

from tests.benchmark.measurements import CHANGE_ZIP_PATH, sample_zip_download, sample_zip_round, milliseconds
from tests.benchmark.performance_baseline import history_sample
from tests.benchmark.seed import REVISIONS


STREAM_PAUSE_SECONDS = 0.024
TRANSFER_HEADER = "x-d06-transfer-probe"


@dataclass
class ZipTiming:
    archive_started: Event = field(default_factory=Event)
    preparation_start: float = 0.0
    compression_start: float = 0.0
    compression_end: float = 0.0
    preparation_end: float = 0.0


class ZipWorkload:
    def __init__(self):
        self.timings = defaultdict(ZipTiming)
        self.streams = []
        self.two_streams = Event()
        self.streams_finished = Event()
        self.stream_lock = Lock()

    def observe_compression(self, monkeypatch):
        from services.exports import change_zip_artifacts

        active = ContextVar("active_d06_zip", default=None)
        prepare = change_zip_artifacts.prepare

        @contextmanager
        def timed_prepare(export_id, source, progress):
            timing = self.timings[source.result_id]
            token = active.set(timing)
            timing.preparation_start = perf_counter()
            try:
                with prepare(export_id, source, progress) as prepared:
                    active.reset(token)
                    token = None
                    timing.preparation_end = perf_counter()
                    yield prepared
            finally:
                if token is not None:
                    active.reset(token)

        class TimedZip(change_zip_artifacts.ZipFile):
            def __enter__(self):
                archive = super().__enter__()
                if self.mode == "w":
                    timing = active.get()
                    timing.compression_start = perf_counter()
                    timing.archive_started.set()
                return archive

            def __exit__(self, *exc):
                try:
                    return super().__exit__(*exc)
                finally:
                    if self.mode == "w":
                        active.get().compression_end = perf_counter()

        monkeypatch.setattr(change_zip_artifacts, "prepare", timed_prepare)
        monkeypatch.setattr(change_zip_artifacts, "ZipFile", TimedZip)

    def wrap(self, app):
        async def measured_app(scope, receive, send):
            if scope["type"] != "http" or dict(scope["headers"]).get(TRANSFER_HEADER.encode()) != b"1":
                await app(scope, receive, send)
                return
            if not scope["path"].startswith(CHANGE_ZIP_PATH + "/") or "/download/file/" not in scope["path"]:
                await app(scope, receive, send)
                return
            stream = None

            async def observe(message):
                nonlocal stream
                if message["type"] == "http.response.body" and message.get("body"):
                    if stream is None:
                        stream = [perf_counter(), None]
                        with self.stream_lock:
                            self.streams.append(stream)
                            if len(self.streams) == 2:
                                self.two_streams.set()
                    await asyncio.sleep(STREAM_PAUSE_SECONDS)
                await send(message)

            try:
                await app(scope, receive, observe)
            finally:
                if stream is not None:
                    with self.stream_lock:
                        stream[1] = perf_counter()
                        if len(self.streams) == 2 and all(window[1] is not None for window in self.streams):
                            self.streams_finished.set()

        return measured_app


def timed_query(client, path, expected=None):
    start = perf_counter()
    status = None
    failure = None
    try:
        response = client.get(path)
        status = response.status_code
        response.raise_for_status()
        if expected is not None and response.json()["data"]["status"] != expected:
            failure = "unexpected_status"
    except (httpx.HTTPError, ValueError, KeyError) as error:
        failure = type(error).__name__
    return {"start": start, "end": perf_counter(), "http_status": status, "failure": failure}


def probe_queries(client, observer, group, request_id, *, until=None):
    versions = [REVISIONS[0]] if group == "same-version" else list(REVISIONS)
    samples = []
    for index in range(1000 if until is not None else 30):
        for size in (20, 100):
            start = perf_counter()
            page = 1 + (index % 2) if size == 20 else 1
            entry = history_sample(client, observer, size, "d06-probe", versions, page=page)
            samples.append({"query": f"history-{size}", "page": page, "start": start, "end": perf_counter(), **entry})
        result = timed_query(client, f"/api/change-results/{request_id}", "SUCCEEDED")
        samples.append({"query": "comparison-progress", **result})
        if until is not None and until():
            break
        sleep(0.005)
    return samples


def sample_contention(workload, temporary_client, owner, peer, observer, group, peer_request, new_result, cached):
    ordinary = probe_queries(peer, observer, group, peer_request)
    workload.streams.clear()
    workload.two_streams.clear()
    workload.streams_finished.clear()
    grant = f"{CHANGE_ZIP_PATH}/{cached['submissions'][0]['export_id']}/download"
    with ThreadPoolExecutor(max_workers=3) as threads:
        transfers = [threads.submit(sample_zip_download, temporary_client, grant, cached["size_bytes"]) for _ in range(2)]
        assert workload.two_streams.wait(15), "未观测到两条并行下载流"
        start = perf_counter()
        packaging = threads.submit(sample_zip_round, owner, str(new_result))
        busy = probe_queries(peer, observer, group, peer_request, until=lambda: packaging.done() and all(
            transfer.done() for transfer in transfers
        ))
        created = packaging.result()
        downloaded = [transfer.result() for transfer in transfers]
        assert workload.streams_finished.wait(15), "未观测到两条下载流的结束"

    compression = workload.timings[new_result]
    for entry in busy:
        streams = sum(begin <= entry["start"] and entry["end"] <= end for begin, end in workload.streams)
        compressing = compression.compression_start <= entry["start"] and entry["end"] <= compression.compression_end
        entry.update(download_streams=streams, during_compression=compressing)
    for entry in ordinary + busy:
        begin, end = entry.pop("start"), entry.pop("end")
        entry.update(start_offset_ms=milliseconds(begin - start), end_offset_ms=milliseconds(end - start),
                     latency_ms=milliseconds(end - begin))
    return {
        "group": group, "stream_pause_ms": milliseconds(STREAM_PAUSE_SECONDS),
        "stream_windows_ms": [[milliseconds(begin - start), milliseconds(end - start)] for begin, end in workload.streams],
        "compression_window_ms": [milliseconds(compression.compression_start - start),
                                  milliseconds(compression.compression_end - start)],
        "idle": ordinary, "busy": busy, "new_zip": created, "downloads": downloaded,
    }
