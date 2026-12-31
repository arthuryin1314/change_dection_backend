import io

import numpy as np
import rasterio
from PIL import Image

from utils.gis.classification_storage import RasterGrid, dataset_matches_grid
from utils.gis.gdal_cache import bounded_gdal_cache

PALETTE = np.array([(0,0,0),(0,0,255),(0,128,0),(128,128,128),(0,255,0),(255,0,0)], dtype=np.uint8)

def _normalize_joint(bands):
    values = bands[np.isfinite(bands)]
    if values.size == 0:
        raise ValueError("原始影像没有可显示的有限像素")
    low, high = np.percentile(values, [2, 98])
    if high <= low:
        low, high = float(values.min()), float(values.max())
    if high <= low:
        return np.zeros(bands.shape, dtype=np.uint8)
    return np.clip(np.nan_to_num((bands - low) / (high - low) * 255, nan=0), 0, 255).astype(np.uint8)

def read_report_rgb(path, max_side=1600, *, allow_grayscale=False):
    # Read the verified TIFF itself. Implicit .ovr/.aux.xml sidecars are not part of its content digest.
    with bounded_gdal_cache(), rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"), rasterio.open(path) as dataset:
        if dataset.count < 3 and not allow_grayscale:
            raise ValueError("原始影像少于三个波段")
        scale = min(1.0, max_side / max(dataset.width, dataset.height))
        height, width = max(1, round(dataset.height * scale)), max(1, round(dataset.width * scale))
        indexes = [1, 2, 3] if dataset.count >= 3 else [1, 1, 1]
        bands = dataset.read(indexes, out_shape=(3,height,width), resampling=rasterio.enums.Resampling.bilinear)
    rgb = np.moveaxis(_normalize_joint(bands.astype(np.float32)), 0, -1)
    output = io.BytesIO()
    # ReportLab can embed this original photo directly as a DCT stream. Categorical maps remain lossless.
    Image.fromarray(rgb, mode="RGB").save(output, format="JPEG", quality=96, subsampling=0)
    return output.getvalue()


def check_report_classification_grid(classes, valid, grid: RasterGrid | None) -> None:
    if grid is None and classes.crs is not None:
        grid = RasterGrid(classes.width, classes.height, classes.crs, classes.transform)
    if grid is None or not dataset_matches_grid(classes, grid) or not dataset_matches_grid(valid, grid):
        raise ValueError("分类图和有效掩膜的网格或数据类型不匹配")


def read_report_classification(classes_path, valid_mask_path, max_side=1600, *, grid: RasterGrid | None = None):
    with (
        bounded_gdal_cache(), rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"),
        rasterio.open(classes_path) as classes, rasterio.open(valid_mask_path) as valid,
    ):
        check_report_classification_grid(classes, valid, grid)
        scale = min(1.0, max_side / max(classes.width, classes.height))
        height, width = max(1, round(classes.height * scale)), max(1, round(classes.width * scale))
        values = classes.read(1, out_shape=(height,width), resampling=rasterio.enums.Resampling.nearest)
        mask = valid.read(1, out_shape=(height,width), resampling=rasterio.enums.Resampling.nearest)
    if np.any(values > 5) or np.any((mask != 0) & (mask != 1)):
        raise ValueError("分类图数据不符合六类结果契约")
    rgb = np.where(mask[..., None] == 1, PALETTE[values], 255).astype(np.uint8)
    output = io.BytesIO()
    Image.fromarray(rgb, mode="RGB").save(output, format="PNG", compress_level=1)
    return output.getvalue()
