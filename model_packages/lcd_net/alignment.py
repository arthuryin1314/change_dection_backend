"""LCD-Net alignment on the ordered first image's grid."""
from contextlib import ExitStack

import rasterio

from rs_runner.alignment import after_validity_on_first_grid, band_validity, same_grid, warp_to_grid


def align_pair(inputs, outputs, bands):
    with ExitStack() as stack:
        stack.enter_context(rasterio.Env(GDAL_TIFF_INTERNAL_MASK=True))
        before, after = [stack.enter_context(rasterio.open(path)) for path in inputs]
        after_read = after if same_grid(after, before) else stack.enter_context(warp_to_grid(after, before, nodata=None))
        after_valid = stack.enter_context(after_validity_on_first_grid(before, after, bands, outputs[0].parent))
        for index, (source, path) in enumerate(zip((before, after_read), outputs)):
            with rasterio.open(path, "w", driver="GTiff", width=before.width, height=before.height,
                               crs=before.crs, transform=before.transform, count=source.count, dtype=source.dtypes[0],
                               tiled=True, compress="deflate", BIGTIFF="IF_SAFER") as destination:
                for _, window in destination.block_windows(1):
                    valid = band_validity(before, bands, window) if index == 0 else after_valid(window)
                    destination.write(source.read(window=window), window=window)
                    destination.write_mask(valid, window=window)
