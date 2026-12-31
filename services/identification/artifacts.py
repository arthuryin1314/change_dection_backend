"""Read-only inspection of the two saved single-period classification rasters."""

from collections import OrderedDict
from contextlib import ExitStack, nullcontext
from dataclasses import dataclass
from pathlib import Path
from threading import Lock

import rasterio
from rasterio.windows import Window

from utils.content_hash import FileIdentity
from utils.gis.classification_result_lock import classification_raster_read_lock
from utils.gis.classification_storage import (
    RasterGrid, classification_pixels_conflict, saved_raster_grid, stored_dataset_matches,
)
from utils.gis.gdal_cache import bounded_gdal_cache


ARTIFACT_NAMES = ("classes.tif", "valid_mask.tif")
_INSPECTION_WINDOW_HEIGHT = 512
_INSPECTION_WINDOW_WIDTH = 1024
# Readers still open both files and check their grid before consulting pixel verification.
_RECENT_VERIFICATIONS_LIMIT = 512
_verification_lock = Lock()
_recent_verifications: OrderedDict[
    tuple[Path | None, Path | None], tuple[RasterGrid, tuple[FileIdentity | None, ...]],
] = OrderedDict()


@dataclass(frozen=True)
class ArtifactCheck:
    status: str
    missing: tuple[str, ...] = ()
    contents: tuple[FileIdentity | None, ...] = ()
    grid: RasterGrid | None = None

    def to_dict(self) -> dict:
        return {"status": self.status, "missing": list(self.missing)}


def artifact_paths(row) -> tuple[Path | None, Path | None]:
    return (
        Path(row.classes_path) if row.classes_path is not None else None,
        Path(row.valid_mask_path) if row.valid_mask_path is not None else None,
    )


def artifact_signatures(paths) -> tuple[FileIdentity | None, ...]:
    signatures = []
    for path in paths:
        try:
            signatures.append(FileIdentity.from_path(path) if path is not None else None)
        except FileNotFoundError:
            # An unavailable storage root is distinct from a missing file in a reachable store.
            path.parent.parent.stat()
            signatures.append(None)
    return tuple(signatures)


def check_artifacts(row, *, verify_pixels: bool = False) -> ArtifactCheck:
    paths = artifact_paths(row)
    confirmed = False
    try:
        try:
            grid = saved_raster_grid(row)
            if grid is not None:
                rasterio.crs.CRS.from_user_input(grid.crs)
        except (TypeError, ValueError):
            return ArtifactCheck("UNVERIFIED")
        if all(path is None for path in paths) or grid is None:
            return ArtifactCheck("UNVERIFIED")

        for root in {path.parent.parent for path in paths if path is not None}:
            root.stat()
        cache = bounded_gdal_cache() if verify_pixels else nullcontext()
        with classification_raster_read_lock(*paths, timeout_seconds=2 if verify_pixels else 0.2), cache:
            signatures = artifact_signatures(paths)
            verification = (grid, signatures)
            with ExitStack() as opened:
                datasets = tuple(_open_artifact(opened, path, grid) if signature is not None else None
                                 for path, signature in zip(paths, signatures, strict=True))
                missing = {name for name, dataset in zip(ARTIFACT_NAMES, datasets, strict=True) if dataset is None}
                if verify_pixels and len(missing) < len(ARTIFACT_NAMES):
                    with _verification_lock:
                        cached = not missing and _recent_verifications.get(paths) == verification
                    if not cached:
                        invalid, inconsistent = _inspect_pixels(*datasets)
                        missing.update(invalid)
                        if inconsistent and not missing:
                            return ArtifactCheck("UNVERIFIED")
            if artifact_signatures(paths) != signatures:
                return ArtifactCheck("UNREADABLE")
        if verify_pixels and not missing:
            with _verification_lock:
                _recent_verifications[paths] = verification
                _recent_verifications.move_to_end(paths)
                if len(_recent_verifications) > _RECENT_VERIFICATIONS_LIMIT:
                    _recent_verifications.popitem(last=False)
            confirmed = True
    except TimeoutError:
        return ArtifactCheck("BUSY")
    except (OSError, rasterio.errors.RasterioError, rasterio.errors.CRSError):
        return ArtifactCheck("UNREADABLE")
    finally:
        if verify_pixels and not confirmed:
            with _verification_lock:
                _recent_verifications.pop(paths, None)
    return ArtifactCheck("MISSING" if missing else "AVAILABLE",
                         tuple(name for name in ARTIFACT_NAMES if name in missing), signatures, grid)


def _inspect_pixels(classes, mask) -> tuple[set[str], bool]:
    reference = classes if classes is not None else mask
    assert reference is not None
    invalid: set[str] = set()
    inconsistent = False
    for row in range(0, reference.height, _INSPECTION_WINDOW_HEIGHT):
        height = min(_INSPECTION_WINDOW_HEIGHT, reference.height - row)
        for column in range(0, reference.width, _INSPECTION_WINDOW_WIDTH):
            width = min(_INSPECTION_WINDOW_WIDTH, reference.width - column)
            window = Window(column, row, width, height)
            values = classes.read(1, window=window) if classes is not None else None
            valid = mask.read(1, window=window) if mask is not None else None
            if values is not None and values.max() > 5:
                invalid.add("classes.tif")
            if valid is not None and valid.max() > 1:
                invalid.add("valid_mask.tif")
            if (not inconsistent and values is not None and valid is not None and valid.min() == 0
                    and classification_pixels_conflict(values, valid)):
                inconsistent = True
    return invalid, inconsistent


def _open_artifact(opened: ExitStack, path, grid):
    with path.open("rb") as stream:
        if stream.read(4) not in (b"II*\0", b"MM\0*", b"II+\0", b"MM\0+"):
            return None
    dataset = opened.enter_context(rasterio.open(path))
    return dataset if stored_dataset_matches(dataset, grid) else None
