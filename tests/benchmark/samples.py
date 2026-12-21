"""Deterministic classification-change artifacts for the ZIP baseline."""

from contextlib import ExitStack
from hashlib import file_digest
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import rasterio
from rasterio.transform import from_origin
from rasterio.windows import Window

from services.change.artifacts import write_change_artifacts
from services.change.transition_matrix import compute_transition_matrix_m2


SAMPLE_EDGE = 8192
SAMPLE_SEED = 34


def build_zip_sample(root: Path, result_id: int, *, edge: int = SAMPLE_EDGE):
    root.mkdir(parents=True, exist_ok=True)
    transform = from_origin(11_600_000, 3_800_000, 10, 10)
    rng = np.random.Generator(np.random.PCG64(SAMPLE_SEED))
    with TemporaryDirectory(prefix="source-", dir=root) as scratch:
        inputs = Path(scratch) / "inputs"
        inputs.mkdir()
        before, after, mask = (inputs / name for name in ("before.tif", "after.tif", "valid.tif"))
        profile = {
            "driver": "GTiff",
            "width": edge,
            "height": edge,
            "count": 1,
            "dtype": "uint8",
            "crs": "EPSG:6933",
            "transform": transform,
        }
        with ExitStack() as stack:
            sources = [stack.enter_context(rasterio.open(path, "w", **profile)) for path in (before, after, mask)]
            for row in range(0, edge, 256):
                height = min(256, edge - row)
                window = Window(0, row, edge, height)
                for source in sources[:2]:
                    source.write(rng.integers(0, 6, (height, edge), dtype=np.uint8), 1, window=window)
                sources[2].write(np.ones((height, edge), dtype=np.uint8), 1, window=window)
        matrix = compute_transition_matrix_m2(before, mask, after, mask)
        metadata = write_change_artifacts(
            before_classes_path=before, before_valid_mask_path=mask,
            after_classes_path=after, after_valid_mask_path=mask,
            result=matrix, storage_root=root, result_id=result_id,
        )

    files = {}
    for path in sorted((root / str(result_id)).iterdir()):
        with path.open("rb") as stream:
            files[path.name] = {"bytes": path.stat().st_size, "sha256": file_digest(stream, "sha256").hexdigest()}
    return metadata, matrix, {
        "width": edge, "height": edge, "seed": SAMPLE_SEED,
        "crs": "EPSG:6933", "pixel_size_crs_units": 10, "files": files,
    }
