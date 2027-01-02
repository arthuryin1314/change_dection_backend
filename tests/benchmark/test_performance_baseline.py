import json
from threading import Lock

import httpx
from PIL import Image
import pytest
import rasterio


def test_zip_sample_produces_reproducible_change_artifacts(tmp_path):
    from tests.benchmark.samples import build_zip_sample

    _, _, first = build_zip_sample(tmp_path, 1, edge=32)
    _, _, second = build_zip_sample(tmp_path, 2, edge=32)

    assert first == second
    assert set(first["files"]) == {"transition.tif", "visualization.png", "legend.json"}
    assert {path.name for path in tmp_path.iterdir()} == {"1", "2"}
    directory = tmp_path / "1"
    with rasterio.open(directory / "transition.tif") as raster:
        assert (raster.width, raster.height, raster.nodata) == (32, 32, 255)
        assert raster.crs.to_epsg() == 6933
        assert set(raster.read(1).flatten()) == set(range(36)) - {0, 7, 14, 21, 28, 35} | {255}
    with Image.open(directory / "visualization.png") as image:
        assert image.size == (32, 32)
    legend = json.loads((directory / "legend.json").read_text(encoding="utf-8"))
    assert len(legend["transitions"]) == 30


def test_zip_round_records_one_background_job_and_detects_download_failure():
    from tests.benchmark.measurements import CHANGE_ZIP_PATH, sample_zip_round

    lock = Lock()
    submitted = polled = authorized = 0

    def handle(request):
        nonlocal submitted, polled, authorized
        with lock:
            if request.method == "POST" and request.url.path == CHANGE_ZIP_PATH:
                assert json.loads(request.content) == {"result_id": "41"}
                submitted += 1
                created = submitted == 1
                return httpx.Response(202 if created else 200, json={"data": {
                    "id": "12", "status": "queued", "created": created,
                }})
            if request.url.path == f"{CHANGE_ZIP_PATH}/12":
                polled += 1
                return httpx.Response(200, json={"data": {
                    "id": "12", "status": "running" if polled == 1 else "ready", "size_bytes": 8,
                }})
            if request.url.path == f"{CHANGE_ZIP_PATH}/12/download":
                authorized += 1
                return httpx.Response(200, json={"data": {"url": f"/file/{authorized}"}})
            if request.url.path == "/file/1":
                return httpx.Response(
                    200, headers={"content-type": "application/zip", "content-length": "8"}, content=b"download",
                )
            assert request.url.path == "/file/2"
            return httpx.Response(500)

    with httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(handle)) as client:
        sample = sample_zip_round(client, "41")

    assert sum(item["created"] for item in sample["submissions"]) == 1
    assert {item["export_id"] for item in sample["submissions"]} == {"12"}
    assert [item["state"] for item in sample["progress"]] == ["running", "ready"]
    assert all(item["failure"] is None for item in sample["submissions"])
    first, failed = sorted(sample["downloads"], key=lambda item: item["http_status"])
    assert first["bytes"] == 8
    assert first["failure"] is None
    assert failed["http_status"] == 500
    assert failed["failure"] == "http_status"


def test_zip_download_distinguishes_first_byte_transfer_and_short_body(tmp_path):
    from tests.benchmark.measurements import sample_zip_download

    def handle(request):
        if request.method == "POST":
            assert request.url.path == "/api/exports/change-zip/12/download"
            return httpx.Response(200, json={"data": {"url": "/file"}})
        return httpx.Response(
            200, headers={"content-type": "application/zip", "content-length": "8"}, content=b"download",
        )

    destination = tmp_path / "sample.zip"
    with httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(handle)) as client:
        sample = sample_zip_download(client, "/api/exports/change-zip/12/download", 8, destination=destination)
        short = sample_zip_download(client, "/file", 9, direct=True)

    assert sample["authorization_http_status"] == sample["http_status"] == 200
    assert sample["failure"] is None and sample["bytes"] == 8
    assert 0 <= sample["first_byte_ms"] <= sample["transfer_ms"] <= sample["response_ms"]
    assert destination.read_bytes() == b"download"
    assert short["authorization_http_status"] is None
    assert short["failure"] == "invalid_zip_response" and short["bytes"] == 8


def test_zip_download_rejects_created_status_for_download_authorization():
    from tests.benchmark.measurements import sample_zip_download

    requests = []

    def handle(request):
        requests.append(request.method)
        if request.method == "POST":
            return httpx.Response(201, json={"data": {"url": "/file"}})
        return httpx.Response(
            200, headers={"content-type": "application/zip", "content-length": "8"}, content=b"download",
        )

    with httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(handle)) as client:
        sample = sample_zip_download(client, "/api/exports/change-zip/12/download", 8)

    assert sample["failure"] == "authorization_http_status"
    assert sample["authorization_http_status"] == 201
    assert sample["http_status"] is None and sample["bytes"] == 0
    assert requests == ["POST"]


def test_zip_download_rejects_partial_content_status_for_complete_archive(tmp_path):
    from tests.benchmark.measurements import sample_zip_download

    def handle(request):
        assert request.method == "GET"
        return httpx.Response(206, headers={
            "content-type": "application/zip", "content-length": "8", "content-range": "bytes 0-7/8",
        }, content=b"download")

    destination = tmp_path / "sample.zip"
    with httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(handle)) as client:
        sample = sample_zip_download(client, "/file", 8, direct=True, destination=destination)

    assert sample["failure"] == "http_status" and sample["http_status"] == 206
    assert sample["bytes"] == 0 and sample["first_byte_ms"] is None
    assert not destination.exists()


@pytest.mark.parametrize("active,expected_p95,expected_max,expected_delta,passed", [
    ([], None, None, None, False),
    ([30] * 29 + [1001], 30, 1001, 10, False),
    ([220] * 30, 220, 220, 200, True),
    ([221] * 30, 221, 221, 201, False),
])
def test_contention_budget_distinguishes_missing_p95_and_per_request_limits(
    active, expected_p95, expected_max, expected_delta, passed,
):
    from tests.benchmark.d06_history_zip import validate_contention

    ordinary = {"query": "history-20", "failure": None}
    busy = {**ordinary, "during_compression": True, "download_streams": 2}
    summary = validate_contention({
        "idle": [{**ordinary, "latency_ms": 20}] * 30,
        "busy": [{**busy, "latency_ms": latency} for latency in active],
    })["history-20"]["busy"]["compression_and_two_downloads"]

    assert summary == {"samples": len(active), "failures": 0, "p95_ms": expected_p95,
                       "max_ms": expected_max, "p95_increase_ms": expected_delta, "pass": passed}
