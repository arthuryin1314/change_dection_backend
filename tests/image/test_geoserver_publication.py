import asyncio
from pathlib import Path

import httpx
import pytest

from utils.gis import geoserver


@pytest.mark.parametrize("conflict", ["store", "coverage"])
def test_repeated_publish_recovers_the_same_batch_after_geoserver_loses_a_response(monkeypatch, conflict):
    source = Path("original.tif")
    layer = "image_map_1_owned_batch"
    file_url = geoserver._to_geoserver_path(source)
    origin = f"{geoserver.GEOSERVER_URL}/rest/workspaces/{geoserver.GEOSERVER_WORKSPACE}"
    stores = f"{origin}/coveragestores"
    store = f"{stores}/{layer}"
    coverages = f"{store}/coverages"
    requests: list[tuple[str, str]] = []

    async def request(method, url, **_kwargs):
        requests.append((method, url))
        responses = {
            ("GET", origin): (200, ""),
            ("POST", stores): (500, "Store already exists") if conflict == "store" else (201, ""),
            ("GET", f"{store}.xml"): (
                200, f"<coverageStore><name>{layer}</name><type>GeoTIFF</type><url>{file_url}</url></coverageStore>",
            ),
            ("POST", coverages): (500, "Coverage already exists") if conflict == "coverage" else (201, ""),
            ("GET", f"{coverages}/{layer}.xml"): (200, f"<coverage><name>{layer}</name></coverage>"),
            ("GET", f"{geoserver.GEOSERVER_URL}/rest/layers/{geoserver.GEOSERVER_WORKSPACE}:{layer}.xml"): (
                200, f"<layer><name>{layer}</name></layer>",
            ),
        }
        status, body = responses[method, url]
        return httpx.Response(status, text=body)

    monkeypatch.setattr(geoserver, "_req", request)
    assert asyncio.run(geoserver.publish_geotiff_layer(source, layer)) == geoserver.build_wms_url(layer)
    assert requests.count(("POST", stores)) == 1
    assert requests.count(("POST", coverages)) == 1


def test_conflicting_store_for_a_different_original_is_not_reused(monkeypatch):
    source = Path("original.tif")
    layer = "image_map_1_owned_batch"
    calls = []

    async def request(method, url, **_kwargs):
        calls.append((method, url))
        if method == "POST":
            assert url.endswith("/coveragestores")
            return httpx.Response(500, text="Store already exists")
        if url.endswith(f"/{layer}.xml"):
            return httpx.Response(
                200, text=f"<coverageStore><name>{layer}</name><type>GeoTIFF</type>"
                "<url>file:///E:/another-image.tif</url></coverageStore>",
            )
        return httpx.Response(200)

    monkeypatch.setattr(geoserver, "_req", request)
    with pytest.raises(geoserver.GeoServerStoreConflictError):
        asyncio.run(geoserver.publish_geotiff_layer(source, layer))
    assert len(calls) == 3
