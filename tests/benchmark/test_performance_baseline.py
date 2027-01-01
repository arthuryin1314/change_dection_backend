import json
from threading import Lock

import httpx
from PIL import Image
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
