from pathlib import Path

import numpy as np
import rasterio
from rasterio.transform import from_origin

from tests.fixtures.pair_alignment import align_pair


def write_raster(path: Path, data: np.ndarray, **overrides) -> Path:
    profile = dict(driver="GTiff", width=data.shape[2], height=data.shape[1],
                   count=data.shape[0], dtype=data.dtype, crs="EPSG:4528",
                   transform=from_origin(500000, 3200000, 0.8, 0.8), nodata=255)
    profile.update(overrides)
    with rasterio.open(path, "w", **profile) as dataset:
        dataset.write(data)
    return path


class ComparePair:
    align_pair = staticmethod(align_pair)

    def load(self) -> None:
        pass

    def predict(self, batch: np.ndarray, *additional: np.ndarray) -> np.ndarray:
        after, = additional
        change = (after[:, 0] > batch[:, 0]).astype(np.float32)
        return np.stack((1 - change, change), axis=1)
