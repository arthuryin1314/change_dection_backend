import json
from threading import Event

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


def test_zip_round_records_light_request_overlapping_compression_and_download_failure():
    from tests.benchmark.measurements import RequestObserver, sample_zip_round

    observer = RequestObserver()
    probed = Event()

    def handle(request):
        if request.url.path == "/api/users/info":
            probed.set()
            return httpx.Response(200, json={"data": {"is_admin": False}})
        trace = observer.traces[request.headers["x-baseline-request"]]
        if request.headers["x-baseline-request"].endswith("-1"):
            return httpx.Response(500)
        with trace.measure_compression():
            assert probed.wait(timeout=5)
        return httpx.Response(
            200, headers={"content-type": "application/zip", "content-length": "8"}, content=b"download",
        )

    with httpx.Client(base_url="http://localhost", transport=httpx.MockTransport(handle)) as client:
        sample = sample_zip_round(client, observer, "/download.zip", "test-1")

    assert sample["probe"]["http_status"] == 200
    assert sample["probe"]["sent_during_compression"]
    first, failed = sample["downloads"]
    assert first["bytes"] == 8
    assert first["compression_ms"] > 0
    assert first["failure"] is None
    assert failed["http_status"] == 500
    assert failed["failure"] == "http_status"
    assert failed["compression_ms"] is None
