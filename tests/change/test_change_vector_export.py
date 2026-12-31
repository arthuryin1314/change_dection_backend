from collections import Counter
from types import SimpleNamespace
import asyncio
from zipfile import ZipFile

import fiona
import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from shapely.geometry import Point, shape


from crud.change import results as crud_results
from services.change.vector_export import get_vector_source
from services.exports import artifacts
from services.exports.sources import MissingSourceRaster, UnavailableSourceRaster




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
    row = SimpleNamespace(id=41, status="SUCCEEDED", mapping_status=None, before_snapshot=None, after_snapshot=None,
                          analysis_identity_sha256=None, calculated_at=None, crs=None, transform=None, raster_width=None, raster_height=None, artifact_metadata={
        "artifact_version": "change-artifacts-v1",
        "transition_geotiff": {"filename": "transition.tif", "media_type": "image/tiff"},
    })

    async def lookup(db, result_id, user_id):
        return row if (result_id, user_id) == (41, 7) else None

    monkeypatch.setattr(crud_results, "get_history_by_id", lookup)
    monkeypatch.setenv("CHANGE_RESULT_ARTIFACT_DIR", str(root))
    monkeypatch.setenv("VECTOR_EXPORT_DIR", str(tmp_path / "vector-exports"))
    return row, raster


def download_vector(file_format, directory):
    source = asyncio.run(get_vector_source(None, 7, "41"))
    artifacts.build(source, 41, file_format)
    path = artifacts.product(41, file_format)
    if file_format == "shp":
        with ZipFile(path) as archive:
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
    _, raster = vector_case
    write_transition(raster, np.array([
        [15, 15, 15, 17, 14, 255, 20],
        [15, 255, 15, 17, 255, 255, 255],
        [15, 15, 15, 255, 255, 255, 255],
        [255, 255, 255, 15, 255, 255, 255],
        [255, 255, 255, 255, 15, 255, 255],
    ], dtype=np.uint8))

    features = download_vector(file_format, tmp_path)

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
    assert list(artifacts.directory(41).iterdir()) == [artifacts.product(41, file_format)]


@pytest.mark.parametrize("file_format", ["gpkg", "shp"])
def test_many_regions_keep_their_own_attributes_holes_and_areas(vector_case, tmp_path, file_format):
    _, raster = vector_case
    # Each strip contains a polygon with two holes and an isolated pixel of the reverse transition.
    strip = np.array([
        [15, 15, 15, 15, 15, 255, 20, 255],
        [15, 255, 15, 255, 15, 255, 255, 255],
        [15, 15, 15, 15, 15, 255, 255, 255],
    ], dtype=np.uint8)
    write_transition(raster, np.tile(strip, (1, 513)))

    features = download_vector(file_format, tmp_path)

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
    _, raster = vector_case
    write_transition(raster, np.full((3, 3), 255, dtype=np.uint8))

    assert download_vector(file_format, tmp_path) == []
    assert list(artifacts.directory(41).iterdir()) == [artifacts.product(41, file_format)]


def test_change_vector_rejects_another_user_and_explains_missing_raster(vector_case):
    row, raster = vector_case
    write_transition(raster, np.array([[15]], dtype=np.uint8))
    assert asyncio.run(get_vector_source(None, 8, "41")) is None
    raster.unlink()
    for metadata in (row.artifact_metadata, None):
        row.artifact_metadata = metadata
        source = asyncio.run(get_vector_source(None, 7, "41"))
        with pytest.raises(MissingSourceRaster):
            artifacts.build(source, 41, "gpkg")
        assert not artifacts.product(41, "gpkg").exists()


def test_saved_grid_damage_fails_generation_without_hiding_the_source(vector_case):
    row, raster = vector_case
    write_transition(raster, np.array([[15]], dtype=np.uint8))
    row.crs, row.raster_width, row.raster_height = "EPSG:32651", 1, 1
    row.transform = [10, 0]
    source = asyncio.run(get_vector_source(None, 7, "41"))
    assert source is not None
    with pytest.raises(UnavailableSourceRaster):
        artifacts.build(source, 41, "gpkg")
    assert not artifacts.product(41, "gpkg").exists()
