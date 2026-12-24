from collections import Counter
from io import BytesIO
import os
import tempfile
from types import SimpleNamespace
from unittest.mock import AsyncMock
from zipfile import ZipFile

import fiona
import numpy as np
import pytest
import rasterio
from fastapi import FastAPI
from fastapi.testclient import TestClient
from rasterio.transform import from_origin
from shapely.geometry import Point, shape

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost/test")

from config.db_config import get_db
from crud.change import results as crud_results
from router.change import routes as change_results
from utils.security.get_user_by_token import get_current_user


pytestmark = pytest.mark.http


URL = "/api/change-results/history/41/vector"
FIELDS = {"before_cls", "after_cls", "change_typ", "area_m2"}
TRANSFORM = from_origin(500000, 3500000, 10, 10)


def write_transition(path, values):
    height, width = values.shape
    with rasterio.open(
        path, "w", driver="GTiff", width=width, height=height, count=1,
        dtype="uint8", crs="EPSG:32651", transform=TRANSFORM, nodata=255,
    ) as dataset:
        dataset.write(values, 1)


@pytest.fixture
def vector_case(tmp_path, monkeypatch):
    root = tmp_path / "artifacts"
    directory = root / "41"
    directory.mkdir(parents=True)
    raster = directory / "transition.tif"
    row = SimpleNamespace(id=41, crs=None, transform=None, raster_width=None, raster_height=None, artifact_metadata={
        "artifact_version": "change-artifacts-v1",
        "transition_geotiff": {"filename": "transition.tif", "media_type": "image/tiff"},
    })

    async def lookup(db, result_id, user_id):
        return row if (result_id, user_id) == (41, 7) else None

    app = FastAPI()
    app.include_router(change_results.router)
    app.dependency_overrides[get_db] = lambda: SimpleNamespace(rollback=AsyncMock())
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7)
    monkeypatch.setattr(crud_results, "get_succeeded_history_by_id", lookup)
    monkeypatch.setenv("CHANGE_RESULT_ARTIFACT_DIR", str(root))
    temporary = tmp_path / "downloads"
    temporary.mkdir()
    monkeypatch.setattr(tempfile, "tempdir", str(temporary))
    return app, row, raster, temporary


def download_vector(app, file_format, directory):
    with TestClient(app) as client:
        response = client.get(URL, params={"format": file_format})
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    if file_format == "gpkg":
        assert response.headers["content-type"] == "application/geopackage+sqlite3"
        assert 'filename="classification-change-41.gpkg"' in response.headers["content-disposition"]
        path = directory / "download.gpkg"
        path.write_bytes(response.content)
    else:
        assert response.headers["content-type"] == "application/zip"
        assert 'filename="classification-change-41.zip"' in response.headers["content-disposition"]
        with ZipFile(BytesIO(response.content)) as archive:
            assert set(archive.namelist()) == {
                f"classification-change.{extension}" for extension in ("shp", "dbf", "shx", "prj", "cpg")
            }
            archive.extractall(directory)
        path = directory / "classification-change.shp"
    with fiona.open(path) as layer:
        assert layer.crs.to_epsg() == 32651
        assert set(layer.schema["properties"]) == FIELDS
        return [(shape(feature.geometry), dict(feature.properties)) for feature in layer]


@pytest.mark.parametrize("file_format", ["gpkg", "shp"])
def test_vector_preserves_transition_direction_adjacency_area_and_hole(vector_case, tmp_path, file_format):
    app, _, raster, temporary = vector_case
    write_transition(raster, np.array([
        [15, 15, 15, 17, 14, 255, 20],
        [15, 255, 15, 17, 255, 255, 255],
        [15, 15, 15, 255, 255, 255, 255],
        [255, 255, 255, 15, 255, 255, 255],
        [255, 255, 255, 255, 15, 255, 255],
    ], dtype=np.uint8))

    features = download_vector(app, file_format, tmp_path)

    assert Counter((p["before_cls"], p["after_cls"], p["change_typ"]) for _, p in features) == {
        ("林地", "道路", "林地 → 道路"): 3,
        ("林地", "房屋建筑", "林地 → 房屋建筑"): 1,
        ("道路", "林地", "道路 → 林地"): 1,
    }
    assert sorted(geometry.area for geometry, _ in features) == [100, 100, 100, 200, 800]
    assert sorted(p["area_m2"] for _, p in features) == pytest.approx(
        [100.08, 100.08, 100.08, 200.16, 800.64], rel=1e-4,
    )
    ring = next(geometry for geometry, _ in features if geometry.area == 800)
    assert ring.is_valid and not ring.intersects(Point(500015, 3499985))
    assert not any(geometry.covers(Point(500045, 3499995)) for geometry, _ in features)
    assert not list(temporary.iterdir())


@pytest.mark.parametrize("file_format", ["gpkg", "shp"])
def test_many_regions_keep_their_own_attributes_holes_and_areas(vector_case, tmp_path, file_format):
    app, _, raster, _ = vector_case
    # Each strip contains a polygon with two holes and an isolated pixel of the reverse transition.
    strip = np.array([
        [15, 15, 15, 15, 15, 255, 20, 255],
        [15, 255, 15, 255, 15, 255, 255, 255],
        [15, 15, 15, 15, 15, 255, 255, 255],
    ], dtype=np.uint8)
    write_transition(raster, np.tile(strip, (1, 513)))

    features = download_vector(app, file_format, tmp_path)

    expected = {0: ("林地 → 道路", 13), 6: ("道路 → 林地", 1)}
    columns = set()
    for geometry, properties in features:
        column = round((geometry.bounds[0] - TRANSFORM.c) / TRANSFORM.a)
        columns.add(column)
        direction, pixels = expected[column % 8]
        assert properties["change_typ"] == direction
        assert geometry.area == pixels * 100
        assert properties["area_m2"] == pytest.approx(pixels * 100.08, rel=1e-4)
    assert len(columns) == len(features) == 1026


@pytest.mark.parametrize("file_format", ["gpkg", "shp"])
def test_unchanged_result_downloads_an_empty_layer_with_fields_and_crs(vector_case, tmp_path, file_format):
    app, _, raster, temporary = vector_case
    write_transition(raster, np.full((3, 3), 255, dtype=np.uint8))

    assert download_vector(app, file_format, tmp_path) == []
    assert not list(temporary.iterdir())


def test_change_vector_rejects_another_user_and_explains_missing_raster(vector_case):
    app, row, raster, temporary = vector_case
    params = {"format": "gpkg"}
    write_transition(raster, np.array([[15]], dtype=np.uint8))
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=8)
    with TestClient(app) as client:
        assert client.get(URL, params=params).status_code == 404

    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7)
    raster.unlink()
    with TestClient(app) as client:
        missing = client.get(URL, params=params)
        row.artifact_metadata = None
        legacy = client.get(URL, params=params)
    for response in (missing, legacy):
        assert response.status_code == 409
        assert response.json() == {"detail": "找不到导出矢量所需的变化图。请在原对比结果中核对是否保存了变化图。"}
    assert not list(temporary.iterdir())
