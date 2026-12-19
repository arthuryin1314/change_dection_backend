"""Verify downloaded #78 vectors against the independent ticket75-v1 reference geometry."""

from argparse import ArgumentParser
import json
from math import isclose
from pathlib import Path
import sys
from zipfile import ZipFile

import fiona
from pyproj import CRS
from shapely.geometry import shape

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from tests.acceptance.ticket75_acceptance import RESULTS, load_reference, reference_areas  # noqa: E402


def verify_vector(path: Path, variant: str, file_format: str) -> dict:
    crs, geometries = load_reference()
    expected_count = 1 if variant == "changed" else 0
    expected_area = reference_areas(geometries)["changed_area_m2"] if expected_count else 0
    source: str | Path
    if file_format == "shp":
        with ZipFile(path) as archive:
            expected_files = sorted(f"binary-change.{ext}" for ext in ("shp", "shx", "dbf", "prj", "cpg"))
            if sorted(archive.namelist()) != expected_files:
                raise ValueError(f"{path}: Shapefile components differ from the expected set")
        source = f"zip://{path.resolve().as_posix()}!binary-change.shp"
        driver = "ESRI Shapefile"
    else:
        source = path
        driver = "GPKG"

    with fiona.open(source) as layer:
        if layer.driver != driver or not CRS.from_wkt(layer.crs_wkt).equals(CRS.from_user_input(crs), ignore_axis_order=True):
            raise ValueError(f"{path}: vector driver or CRS differs from the expected {driver}, {crs}")
        fields = {name: definition.split(":", 1)[0] for name, definition in layer.schema["properties"].items()}
        if layer.schema["geometry"] not in {"Polygon", "MultiPolygon"} or fields != {
            "change_typ": "str", "area_m2": "float",
        }:
            raise ValueError(f"{path}: expected a polygon layer with text change_typ and numeric area_m2 fields")
        if len(layer) != expected_count:
            raise ValueError(f"{path}: expected {expected_count} features, found {len(layer)}")
        geometry_area_m2 = attribute_area_m2 = 0.0
        if expected_count:
            (feature,) = layer
            geometry = shape(feature.geometry)
            if not geometry.is_valid or not geometry.equals(shape(geometries["change"])):
                raise ValueError(f"{path}: vector location or boundaries differ from the reference")
            geometry_area_m2 = geometry.area  # ticket75-v1 is in an equal-area, metre-based CRS.
            attribute_area_m2 = feature.properties["area_m2"]
            if feature.properties["change_typ"] != "检测到变化" or not all(
                isclose(area, expected_area, rel_tol=0, abs_tol=0.1)
                for area in (geometry_area_m2, attribute_area_m2)
            ):
                raise ValueError(f"{path}: expected 检测到变化 and {expected_area} m²")
    return {"crs": crs, "features": expected_count, "geometry_area_m2": geometry_area_m2,
            "attribute_area_m2": attribute_area_m2}


def main() -> None:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("variant", choices=RESULTS)
    parser.add_argument("gpkg", type=Path)
    parser.add_argument("shp_zip", type=Path)
    args = parser.parse_args()
    print(json.dumps({
        "gpkg": verify_vector(args.gpkg, args.variant, "gpkg"),
        "shp": verify_vector(args.shp_zip, args.variant, "shp"),
    }, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
