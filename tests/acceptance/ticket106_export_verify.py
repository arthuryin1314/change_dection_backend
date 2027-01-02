"""Check raster and vector downloads against the analytically enumerable #106 samples."""

from collections import Counter
from hashlib import sha256
import json
import math
from pathlib import Path
import sys
from zipfile import ZipFile

import fiona
import numpy as np
from PIL import Image
import rasterio
from rasterio.features import rasterize
from rasterio.transform import from_origin
from shapely.geometry import shape


CLASSES = ["其他／背景", "水系", "林地", "道路", "种植土地", "房屋建筑"]
CATEGORY_RGB = [(0, 0, 0), (0, 0, 255), (0, 128, 0), (128, 128, 128), (0, 255, 0), (255, 0, 0)]
CRS = rasterio.crs.CRS.from_epsg(4528)
BEFORE_GRID = from_origin(40_500_000, 3_550_000, 7, 3)
OVERLAP_GRID = from_origin(40_500_091, 3_549_985, 7, 3)
CELL_AREA = 21
NODATA = 255


def label_before(x, y):
    if (x < 24 and y < 12) or (39 <= x < 42 and y >= 34):
        return NODATA
    return (x // 7 + y // 9) % 6


def label_after(x, y):
    if y < 2 or (11 <= y <= 16 and 20 <= x <= 23):
        return NODATA
    return (x // 5 + 2 * (y // 6)) % 6


def reference(zero=False):
    # The after origin is 13 columns east and 5 rows south in the nonzero case.
    left, top = (0, 0) if zero else (13, 5)
    before = np.array([[label_before(x, y) for x in range(64)] for y in range(64)], dtype="uint8")
    after = before.copy() if zero else np.array(
        [[label_after(x, y) for x in range(64)] for y in range(64)], dtype="uint8")
    paired = Counter()
    transition = np.full((64 - top, 64 - left), NODATA, dtype="uint8")
    binary = np.full((64, 64), NODATA, dtype="uint8")
    for y in range(top, 64):
        for x in range(left, 64):
            first, second = int(before[y, x]), int(after[y - top, x - left])
            if NODATA in (first, second):
                continue
            paired[first, second] += 1
            changed = first != second
            binary[y, x] = int(changed)
            if changed:
                transition[y - top, x - left] = first * 6 + second
    matrix = np.array([[paired[before_id, after_id] for after_id in range(6)] for before_id in range(6)])
    return before, after, matrix, transition, binary


def grid_check(raster, expected, transform):
    assert raster.crs == CRS and raster.transform == transform and raster.nodata == NODATA
    np.testing.assert_array_equal(raster.read(1), expected)


def properties_code(source, properties):
    if source == "identification":
        return CLASSES.index(properties["class_name"])
    if source == "classification_change":
        before, after = properties["before_cls"], properties["after_cls"]
        assert before != after and properties["change_typ"] == f"{before} → {after}"
        return CLASSES.index(before) * 6 + CLASSES.index(after)
    assert properties["change_typ"] == "检测到变化"
    return 1


def check_vector(path, entry, expected, transform):
    assert sha256(path.read_bytes()).hexdigest() == entry["sha256"]
    if entry["format"] == "shp":
        with ZipFile(path) as archive:
            assert archive.testzip() is None
            assert sorted(Path(item).suffix for item in archive.namelist()) == [".cpg", ".dbf", ".prj", ".shp", ".shx"]
        datasource, driver = "zip://" + path.as_posix(), "ESRI Shapefile"
    else:
        datasource, driver = path, "GPKG"
    values = []
    area_m2 = 0.0
    geometry_area = 0.0
    polygon_bounds = []
    with fiona.open(datasource) as layer:
        assert layer.driver == driver and rasterio.crs.CRS.from_wkt(layer.crs_wkt) == CRS
        fields = list(layer.schema["properties"])
        for feature in layer:
            geometry = shape(feature.geometry)
            assert geometry.is_valid and not geometry.is_empty and feature.properties["area_m2"] > 0
            geometry_area += geometry.area
            area_m2 += feature.properties["area_m2"]
            polygon_bounds.append(geometry.bounds)
            values.append((feature.geometry, properties_code(entry["source"], feature.properties)))
    actual = (rasterize(values, out_shape=expected.shape, fill=NODATA, transform=transform, dtype="uint8")
              if values else np.full_like(expected, NODATA))
    np.testing.assert_array_equal(actual, expected)
    ys, xs = np.where(expected != NODATA)
    bounds = None
    if xs.size:
        left, top = transform * (int(xs.min()), int(ys.min()))
        right, bottom = transform * (int(xs.max()) + 1, int(ys.max()) + 1)
        bounds = [left, bottom, right, top]
        assert bounds == [min(x[0] for x in polygon_bounds), min(x[1] for x in polygon_bounds),
                          max(x[2] for x in polygon_bounds), max(x[3] for x in polygon_bounds)]
    assert math.isclose(geometry_area, xs.size * CELL_AREA, abs_tol=0.00001)
    assert math.isclose(area_m2, xs.size * CELL_AREA, abs_tol=0.001)
    return entry | {"driver": driver, "crs": CRS.to_string(), "fields": fields, "bounds": bounds,
                    "features": len(values), "pixelCount": int(xs.size), "pixelDisagreements": 0,
                    "areaM2": round(area_m2, 6), "geometryAreaM2": round(geometry_area, 6)}


def number(cell):
    return float(cell.split()[0].replace(",", ""))


def pair_label(code):
    return CLASSES[code // 6] + " → " + CLASSES[code % 6]


def check_comparison(directory, page, label, matrix, transition, transform):
    suffix = "-zero" if label.endswith("zero") else ""
    data = page["data"]
    assert data["status"] == data["mapping_status"] == "SUCCEEDED"
    area = matrix * CELL_AREA
    np.testing.assert_allclose(data["matrix_m2"], area, rtol=0, atol=0.001)
    assert abs(data["common_valid_area_m2"] - area.sum()) < 0.001
    assert data["grid"]["transform"] == list(transform)[:6]
    assert data["grid"]["crs"] == CRS.to_string()
    directed = matrix.copy()
    np.fill_diagonal(directed, 0)
    totals = data["transition"]
    np.testing.assert_array_equal(totals["transition_pixel_counts"], directed.flatten())
    np.testing.assert_allclose(totals["transition_area_m2"], directed.flatten() * CELL_AREA, rtol=0, atol=0.001)
    assert totals["unchanged_pixel_count"] == matrix.trace()
    assert totals["nodata_pixel_count"] == transition.size - matrix.sum()
    assert abs(totals["unchanged_area_m2"] - matrix.trace() * CELL_AREA) < 0.001
    assert abs(totals["nodata_area_m2"] - (transition.size - matrix.sum()) * CELL_AREA) < 0.001
    assert page["tableM2"][0] == ["前期 ＼ 后期", *CLASSES]
    assert [row[0] for row in page["tableM2"][1:]] == CLASSES
    matrix_m2 = [[number(cell) for cell in row[1:]] for row in page["tableM2"][1:]]
    matrix_ha = [[number(cell) for cell in row[1:]] for row in page["tableHa"][1:]]
    np.testing.assert_array_equal(matrix_m2, area)
    np.testing.assert_allclose(matrix_ha, area / 10000, rtol=0, atol=0.00005)
    np.testing.assert_array_equal([number(cell.removesuffix("平方米")) for cell in page["diagonal"]], np.diag(area))
    assert page["axis"] == "行表示变化前，列表示变化后；统计范围为两期共同有效区域。"
    with rasterio.open(directory / f"classification{suffix}-transition.tif") as raster:
        grid_check(raster, transition, transform)
    palette = json.loads((directory / f"classification{suffix}-legend.json").read_text(encoding="utf-8"))
    actual_codes = sorted(set(np.unique(transition)) - {NODATA})
    assert palette["encoding"]["formula"] == "before_id * 6 + after_id"
    assert [item["code"] for item in palette["transitions"]] == actual_codes
    with Image.open(directory / f"classification{suffix}-visualization.png") as image:
        pixels = np.array(image.convert("RGBA"))
    assert np.all(pixels[transition == NODATA, 3] == 0)
    for index, item in enumerate(palette["transitions"]):
        code = item["code"]
        assert item["before"]["name"] == CLASSES[code // 6] and item["after"]["name"] == CLASSES[code % 6]
        color = tuple(bytes.fromhex(item["color"].lstrip("#")))
        assert np.all(pixels[transition == code] == (*color, 255))
        assert page["legend"][index].splitlines() == [pair_label(code), f"{directed.flat[code]:,}"]
        name, count, area_text = page["stats"][index].split("\t")
        assert (name, number(count), number(area_text)) == (pair_label(code), directed.flat[code], area.flat[code])
    assert len(page["stats"]) == len(page["legend"]) == len(actual_codes)
    return {"classes": CLASSES, "matrixCells": 36, "matrixPixels": matrix.tolist(), "matrixM2Ideal": area.tolist(),
            "matrixM2Raw": data["matrix_m2"], "beforeRowTotals": matrix.sum(axis=1).tolist(),
            "afterColumnTotals": matrix.sum(axis=0).tolist(), "diagonalPixels": np.diag(matrix).tolist(),
            "validPixels": int(matrix.sum()), "changedPixels": int(directed.sum()),
            "nodataPixels": totals["nodata_pixel_count"], "directedCodes": [int(code) for code in actual_codes],
            "grid": data["grid"], "rounding": {"pageM2": matrix_m2, "pageHa": matrix_ha,
                                                "m2AbsErrorMaximum": float(np.max(np.abs(data["matrix_m2"] - area)))}}


def check_binary(directory, page, label, mask):
    data = page["data"]
    counts = {value: int((mask == value).sum()) for value in (0, 1, NODATA)}
    valid = counts[0] + counts[1]
    ratio = counts[1] / valid
    assert data["status"] == "SUCCEEDED" and data["raster_status"] == "available"
    assert data["artifact"]["valid_pixels"] == valid and data["changed_pixels"] == counts[1]
    assert abs(data["changed_area_m2"] - counts[1] * CELL_AREA) < 0.001
    assert abs(data["valid_area_m2"] - valid * CELL_AREA) < 0.001
    assert abs(data["change_ratio"] - ratio) < 0.0000001
    with rasterio.open(directory / (label + ".tif")) as raster:
        grid_check(raster, mask, BEFORE_GRID)
    with Image.open(directory / (label + "-preview.png")) as image:
        pixels = np.array(image.convert("RGBA"))
    assert np.all(pixels[mask == 0] == (0, 0, 0, 255))
    assert np.all(pixels[mask == 1] == (255, 255, 255, 255))
    assert np.all(pixels[mask == NODATA, 3] == 0)
    stats = page["stats"]
    assert stats == [f"{counts[1] * CELL_AREA:,} 平方米", f"{valid * CELL_AREA:,} 平方米",
                     f"{100 * ratio:.2f}".rstrip("0").rstrip(".") + "%"]
    assert page["legend"] == ["黑色：未变化", "白色：发生变化", "蓝色棋盘格：无有效数据"]
    return {"validPixels": valid, "unchangedPixels": counts[0], "changedPixels": counts[1],
            "nodataPixels": counts[NODATA], "ratioRaw": data["change_ratio"], "pageStats": stats,
            "grid": data["artifact"], "raster": page["raster"]}


def main():
    directory, output = map(Path, sys.argv[1:])
    browser = json.loads((directory / "browser.json").read_text(encoding="utf-8"))
    assert browser["completed"] and browser["errors"] == []
    before, _, matrix, transition, binary = reference()
    _, _, zero_matrix, zero_transition, zero_binary = reference(zero=True)
    with Image.open(directory / "identification-render.png") as image:
        rendered = np.array(image.convert("RGBA"))
    for code in range(1, 6):
        assert np.all(rendered[before == code] == (*CATEGORY_RGB[code], 180))
    assert np.all(rendered[(before == 0) | (before == NODATA), 3] == 0)
    vectors = []
    sample = {"identification": (before, BEFORE_GRID), "classification": (transition, OVERLAP_GRID),
              "classification-zero": (zero_transition, BEFORE_GRID),
              "binary": (np.where(binary == 1, 1, NODATA).astype("uint8"), BEFORE_GRID),
              "binary-zero": (np.full_like(zero_binary, NODATA), BEFORE_GRID)}
    assert len(browser["vectors"]) == len(sample) * 2
    for entry in browser["vectors"]:
        vectors.append(check_vector(directory / entry["file"], entry, *sample[entry["label"]]))
    for label in sample:
        gpkg, shp = [item for item in vectors if item["label"] == label]
        assert (gpkg["format"], shp["format"]) == ("gpkg", "shp")
        assert all(gpkg[key] == shp[key] for key in ("fields", "pixelCount", "features", "bounds", "geometryAreaM2"))
    pages = browser["pages"]
    comparisons = {
        "classification": check_comparison(directory, pages["classification"], "classification", matrix, transition, OVERLAP_GRID),
        "classification-zero": check_comparison(directory, pages["classification-zero"], "classification-zero",
                                                 zero_matrix, zero_transition, BEFORE_GRID),
        "binary": check_binary(directory, pages["binary"], "binary", binary),
        "binary-zero": check_binary(directory, pages["binary-zero"], "binary-zero", zero_binary),
    }
    identification = pages["identification"] | {"transparentBackgroundPixels": int((before == 0).sum()),
                                                 "transparentInvalidPixels": int((before == NODATA).sum())}
    report = {"runId": browser["runId"], "browser": browser["browser"], "identification": identification,
              "comparisons": comparisons, "vectors": vectors, "boundaries": browser["boundaries"]}
    output.write_text(json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
