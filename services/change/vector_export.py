from pathlib import Path

import rasterio
from pyproj import CRS

from services.change.artifacts import NODATA_VALUE, open_transition_raster
from schemas.model.classification import CLASS_NAMES
from utils.gis.raster_vector_export import VectorFormat, raster_polygons, write_vector_file
from utils.gis.classification_storage import RasterGrid
from services.change.transition_matrix import CLASS_COUNT


def export_classification_change_vector(
    raster_path: Path, directory: Path, file_format: VectorFormat, grid: RasterGrid | None = None,
) -> Path:
    with open_transition_raster(raster_path, grid) as transition:
        crs = CRS.from_wkt(transition.crs.to_wkt())
        polygons = raster_polygons(
            rasterio.band(transition, 1), transition.read_masks(1), transition.transform, crs,
        )

        def features():
            for code, polygon, area_m2 in polygons:
                before_id, after_id = divmod(code, CLASS_COUNT)
                if code == NODATA_VALUE or before_id == after_id:
                    continue
                before, after = CLASS_NAMES[before_id], CLASS_NAMES[after_id]
                yield polygon, {
                    "before_cls": before,
                    "after_cls": after,
                    "change_typ": f"{before} → {after}",
                    "area_m2": area_m2,
                }

        return write_vector_file(
            directory, "classification-change", file_format, crs,
            {"before_cls": "str:80", "after_cls": "str:80", "change_typ": "str:160", "area_m2": "float"},
            features(),
        )
