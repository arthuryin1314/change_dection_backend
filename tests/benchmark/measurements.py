"""Observe SQL and archive creation on the original HTTP request path."""

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
import re
from threading import Barrier, Event
from time import perf_counter
from zipfile import ZipFile

import httpx


PROBE_PATH = "/api/users/info"
ZIP_CONCURRENCY = 2
REQUEST_HEADER = "x-baseline-request"
_MODEL_TABLE = re.compile(r"\b(?:system_models|system_model_versions|model_library)\b", re.IGNORECASE)
_request_trace: ContextVar["RequestTrace | None"] = ContextVar("request_trace", default=None)


def milliseconds(seconds: float) -> float:
    return round(seconds * 1000, 3)


@dataclass
class RequestTrace:
    compression_signal: Event | None = None
    sql_statements: int = 0
    model_statements: int = 0
    compression_started: float | None = None
    compression_finished: float | None = None

    @contextmanager
    def measure_compression(self):
        self.compression_started = perf_counter()
        if self.compression_signal is not None:
            self.compression_signal.set()
        try:
            yield
        finally:
            self.compression_finished = perf_counter()


class RequestObserver:
    def __init__(self):
        self.traces: dict[str, RequestTrace] = {}

    def wrap(self, app):
        async def measured_app(scope, receive, send):
            if scope["type"] != "http":
                await app(scope, receive, send)
                return
            request_id = dict(scope["headers"]).get(REQUEST_HEADER.encode("ascii"), b"").decode("latin-1")
            token = _request_trace.set(self.traces.get(request_id))
            try:
                await app(scope, receive, send)
            finally:
                _request_trace.reset(token)

        return measured_app

    @staticmethod
    def count_sql(_conn, _cursor, statement, _parameters, _context, _executemany):
        trace = _request_trace.get()
        if trace is not None:
            trace.sql_statements += 1
            if _MODEL_TABLE.search(statement):
                trace.model_statements += 1


@contextmanager
def measured_zip_file(*args, **kwargs):
    trace = _request_trace.get()
    with trace.measure_compression() if trace is not None else nullcontext():
        with ZipFile(*args, **kwargs) as archive:
            yield archive


def sample_probe(client: httpx.Client) -> dict:
    started = perf_counter()
    status = None
    failure = None
    try:
        response = client.get(PROBE_PATH)
        status = response.status_code
        if status != 200:
            failure = "http_status"
    except httpx.RequestError as error:
        failure = type(error).__name__
    return {
        "started": started, "response_ms": milliseconds(perf_counter() - started),
        "http_status": status, "failure": failure,
    }


def sample_zip_round(client: httpx.Client, observer: RequestObserver, path: str, label: str) -> dict:
    signal = Event()
    ready = Barrier(ZIP_CONCURRENCY)
    batch_started = perf_counter()

    def download(request_id):
        ready.wait()
        started = perf_counter()
        status = None
        size = 0
        failure = None
        try:
            with client.stream("GET", path, headers={REQUEST_HEADER: request_id}) as response:
                status = response.status_code
                for chunk in response.iter_bytes():
                    size += len(chunk)
                if status != 200:
                    failure = "http_status"
                elif (response.headers.get("content-type") != "application/zip"
                      or response.headers.get("content-length") != str(size) or size == 0):
                    failure = "invalid_zip_response"
        except httpx.RequestError as error:
            failure = type(error).__name__
        return started, milliseconds(perf_counter() - started), status, size, failure

    traces = {f"{label}-{index}": RequestTrace(compression_signal=signal) for index in range(ZIP_CONCURRENCY)}
    observer.traces.update(traces)
    with ThreadPoolExecutor(max_workers=ZIP_CONCURRENCY) as executor:
        tasks = [executor.submit(download, request_id) for request_id in traces]

        def finished(_task):
            if all(task.done() for task in tasks):
                signal.set()

        for task in tasks:
            task.add_done_callback(finished)
        signal.wait()
        probe = sample_probe(client)
        downloads = []
        overlaps = False
        for trace, task in zip(traces.values(), tasks, strict=True):
            started, elapsed, status, size, failure = task.result()
            compression_ms = None
            compression_offset_ms = None
            if trace.compression_started is not None and trace.compression_finished is not None:
                compression_ms = milliseconds(trace.compression_finished - trace.compression_started)
                compression_offset_ms = milliseconds(trace.compression_started - batch_started)
                overlaps |= trace.compression_started <= probe["started"] <= trace.compression_finished
            downloads.append({
                "start_offset_ms": milliseconds(started - batch_started), "response_ms": elapsed,
                "http_status": status, "bytes": size, "failure": failure,
                "compression_start_offset_ms": compression_offset_ms, "compression_ms": compression_ms,
            })
    probe["start_offset_ms"] = milliseconds(probe.pop("started") - batch_started)
    probe["sent_during_compression"] = overlaps
    return {"downloads": downloads, "probe": probe}
