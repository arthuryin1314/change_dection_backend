"""Observe history SQL and the separate ZIP submission, readiness and download requests."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import ContextVar
from dataclasses import dataclass
import re
from threading import Barrier
from time import perf_counter, sleep

import httpx


CHANGE_ZIP_PATH = "/api/exports/change-zip"
ZIP_CONCURRENCY = 2
REQUEST_HEADER = "x-baseline-request"
_MODEL_TABLE = re.compile(r"\b(?:system_models|system_model_versions)\b", re.IGNORECASE)
_request_trace: ContextVar["RequestTrace | None"] = ContextVar("request_trace", default=None)


def milliseconds(seconds: float) -> float:
    return round(seconds * 1000, 3)


@dataclass
class RequestTrace:
    sql_statements: int = 0
    model_statements: int = 0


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


def sample_zip_round(client: httpx.Client, result_id: str) -> dict:
    requests_ready = Barrier(ZIP_CONCURRENCY)
    batch_started = perf_counter()

    def submit():
        requests_ready.wait()
        started = perf_counter()
        sample = {"http_status": None, "failure": None}
        try:
            response = client.post(CHANGE_ZIP_PATH, json={"result_id": result_id})
            sample["http_status"] = response.status_code
            if response.status_code in (200, 202):
                item = response.json()["data"]
                sample.update(export_id=item["id"], state=item["status"], created=item["created"])
            else:
                sample["failure"] = "http_status"
        except (httpx.RequestError, ValueError, KeyError) as error:
            sample["failure"] = type(error).__name__
        return {"response_ms": milliseconds(perf_counter() - started), **sample}

    def download():
        started = perf_counter()
        status = None
        size = 0
        failure = None
        authorization_ms = None
        first_byte_ms = None
        try:
            authorization = client.post(f"{detail_path}/download")
            authorization_ms = milliseconds(perf_counter() - started)
            if authorization.status_code != 200:
                return {"authorization_http_status": authorization.status_code,
                        "authorization_ms": authorization_ms, "failure": "authorization_http_status"}
            path = authorization.json()["data"]["url"]
            transfer_started = perf_counter()
            with client.stream("GET", path) as response:
                status = response.status_code
                for chunk in response.iter_bytes():
                    if first_byte_ms is None:
                        first_byte_ms = milliseconds(perf_counter() - transfer_started)
                    size += len(chunk)
                if status != 200:
                    failure = "http_status"
                elif (response.headers.get("content-type") != "application/zip"
                      or response.headers.get("content-length") != str(size)
                      or size != ready_size or size == 0):
                    failure = "invalid_zip_response"
        except (httpx.RequestError, ValueError, KeyError) as error:
            failure = type(error).__name__
        return {
            "response_ms": milliseconds(perf_counter() - started), "authorization_ms": authorization_ms,
            "first_byte_ms": first_byte_ms, "http_status": status, "bytes": size, "failure": failure,
        }

    result = {"submissions": [], "progress": [], "downloads": [], "failure": None}
    with ThreadPoolExecutor(max_workers=ZIP_CONCURRENCY) as executor:
        submissions = list(executor.map(lambda _: submit(), range(ZIP_CONCURRENCY)))
        result["submissions"] = submissions
        if any(item["failure"] for item in submissions) or len({item["export_id"] for item in submissions}) != 1:
            result["failure"] = "submission_failed_or_not_deduplicated"
            return result
        detail_path = f"{CHANGE_ZIP_PATH}/{submissions[0]['export_id']}"
        deadline = perf_counter() + 1800
        try:
            while perf_counter() < deadline:
                started = perf_counter()
                response = client.get(detail_path)
                elapsed = milliseconds(perf_counter() - started)
                response.raise_for_status()
                item = response.json()["data"]
                state = item["status"]
                result["progress"].append({"state": state, "response_ms": elapsed, "progress": item.get("progress")})
                if state == "ready":
                    result["ready_ms"] = milliseconds(perf_counter() - batch_started)
                    ready_size = item["size_bytes"]
                    result["downloads"] = list(executor.map(lambda _: download(), range(ZIP_CONCURRENCY)))
                    return result
                if state not in ("queued", "running"):
                    result["failure"] = f"terminal_{state}"
                    return result
                sleep(0.1)
        except (httpx.HTTPError, ValueError, KeyError) as error:
            result["failure"] = type(error).__name__
            return result
        result["failure"] = "readiness_timeout"
        return result
