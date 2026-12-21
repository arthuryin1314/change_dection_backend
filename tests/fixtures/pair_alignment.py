"""First-grid alignment example for small GeoTIFFs."""

from collections.abc import Sequence
from pathlib import Path

import numpy as np
import rasterio
from rasterio.warp import Resampling, reproject


def align_pair(inputs: Sequence[Path], outputs: Sequence[Path], bands: list[int]) -> None:
    with rasterio.open(inputs[0]) as before, rasterio.open(inputs[1]) as after:
        grid = {"crs": before.crs, "transform": before.transform}
        warp = {
            "src_crs": after.crs, "src_transform": after.transform,
            "dst_crs": before.crs, "dst_transform": before.transform,
            "resampling": Resampling.nearest,
        }
        # Resample validity separately so a NoData hole in any selected band
        # remains invalid and pixels outside the later image have no coverage.
        before_valid = np.all(before.read_masks(bands) > 0, axis=0)
        after_valid = np.all(after.read_masks(bands) > 0, axis=0).astype(np.uint8)
        aligned_valid = np.zeros(before.shape, dtype=np.uint8)
        aligned_pixels = np.zeros((after.count, *before.shape), dtype=after.dtypes[0])
        reproject(after.read(), aligned_pixels, **warp)
        reproject(after_valid, aligned_valid, **warp)

        rasters = ((before.read(), before_valid), (aligned_pixels, aligned_valid != 0))
        with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=True):
            for path, (pixels, valid) in zip(outputs, rasters):
                with rasterio.open(path, "w", driver="GTiff", width=before.width, height=before.height,
                                   count=pixels.shape[0], dtype=pixels.dtype, **grid) as destination:
                    destination.write(pixels)
                    destination.write_mask(valid)
