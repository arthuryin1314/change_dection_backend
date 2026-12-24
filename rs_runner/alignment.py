"""Spatial checks for the optional first-grid-nearest/v1 package contract."""
from contextlib import contextmanager
from math import isclose
from pathlib import Path
from tempfile import TemporaryDirectory

import numpy as np
import rasterio
from rasterio.errors import CRSError, TransformError
from rasterio.vrt import WarpedVRT
from rasterio.warp import transform, transform_bounds


class NoSpatialOverlapError(ValueError):
    """The original raster bounds do not overlap."""


class NoCommonValidPixelsError(ValueError):
    """The inputs have no shared valid cells on the result grid."""


class AlignmentValidationError(ValueError):
    """The model package could not produce conforming aligned rasters."""

    def __init__(self, message: str, *, source: str, checks: tuple[str, ...]):
        super().__init__(message)
        self.source = source
        self.checks = checks


ALIGNMENT_VALIDATION_FAILED = "ALIGNMENT_VALIDATION_FAILED"
ALIGNMENT_CHECKS = frozenset({
    "crs", "transform", "resolution", "shape", "driver", "bands",
    "mask_expanded", "mask_common_missing", "adapter_missing_alignment", "aligned_rasters_unavailable",
})


ALIGNMENT_FAILURES = {
    NoSpatialOverlapError: (3, "NO_SPATIAL_OVERLAP", "两张影像没有重叠区域，请选择覆盖同一地区的两张影像"),
    NoCommonValidPixelsError: (4, "NO_COMMON_VALID_PIXELS", "两张影像有重叠，但重叠处没有共同有效像素。请选择重叠处都有有效数据的影像"),
    AlignmentValidationError: (5, ALIGNMENT_VALIDATION_FAILED, "模型包对齐结果校验失败，请检查模型包"),
}


def _equivalent_geotiff_crs(actual, reference):
    # The TIFF driver can reorder projected axes and round ellipsoid flattening.
    # Compare the full definitions so a different datum, unit or projection
    # cannot pass on the strength of a coordinate transformation alone.
    definitions = [crs.to_dict(projjson=True) for crs in (actual, reference.crs)]
    ellipsoids = []
    for definition in definitions:
        if definition["type"] != "ProjectedCRS":
            return False
        axes = definition["coordinate_system"]["axis"]
        if sorted(axis["direction"] for axis in axes) != ["east", "north"]:
            return False
        axes.sort(key=lambda axis: axis["direction"])
        datum = definition["base_crs"].get("datum")
        if datum is None or "ellipsoid" not in datum or "inverse_flattening" not in datum["ellipsoid"]:
            return False
        ellipsoids.append(datum["ellipsoid"])
    actual_ellipsoid, reference_ellipsoid = ellipsoids
    if not isclose(actual_ellipsoid["inverse_flattening"], reference_ellipsoid["inverse_flattening"],
                   rel_tol=0, abs_tol=1e-10):
        return False
    actual_ellipsoid["inverse_flattening"] = reference_ellipsoid["inverse_flattening"]
    if definitions[0] != definitions[1]:
        return False

    points = ((0, 0), (reference.width / 2, reference.height / 2), (reference.width, reference.height))
    xs, ys = zip(*(reference.transform * point for point in points))
    try:
        actual_xs, actual_ys = transform(reference.crs, actual, xs, ys)
    except (CRSError, TransformError):
        return False
    tolerance = min(reference.res) * 1e-6
    return all(abs(x - actual_x) <= tolerance and abs(y - actual_y) <= tolerance
               for x, y, actual_x, actual_y in zip(xs, ys, actual_xs, actual_ys))


def _same_crs(dataset, reference):
    if dataset.crs is None or reference.crs is None:
        return False
    epsg = reference.crs.to_epsg()
    return (dataset.crs == reference.crs or (epsg is not None and dataset.crs.to_epsg() == epsg)
            or _equivalent_geotiff_crs(dataset.crs, reference))


def same_grid(dataset, reference):
    return ((dataset.transform, dataset.res, dataset.shape) == (reference.transform, reference.res, reference.shape)
            and _same_crs(dataset, reference))


def check_overlap(before, after):
    west, south, east, north = transform_bounds(after.crs, before.crs, *after.bounds)
    bounds = before.bounds
    if max(west, bounds.left) >= min(east, bounds.right) or max(south, bounds.bottom) >= min(north, bounds.top):
        raise NoSpatialOverlapError(ALIGNMENT_FAILURES[NoSpatialOverlapError][2])


def band_validity(dataset, bands, window):
    return (dataset.read_masks(bands, window=window) > 0).all(axis=0)


def warp_to_grid(dataset, reference, *, nodata):
    # Both the imagery and the independently checked validity raster use nearest
    # source centers. A tiny nonzero tolerance keeps GDAL's VRT transformer active.
    # Validity uses the original band masks; automatic alpha would erase valid
    # RGB samples where an explicit nodata value takes precedence over alpha.
    return WarpedVRT(dataset, crs=reference.crs, transform=reference.transform,
                     width=reference.width, height=reference.height, tolerance=1e-10,
                     src_nodata=nodata, nodata=nodata, src_alpha=-1)


@contextmanager
def after_validity_on_first_grid(before, after, bands, scratch: Path):
    """Read selected-band validity by window, including GDAL masks and holes."""
    if same_grid(after, before):
        yield lambda window: band_validity(after, bands, window)
        return

    # Warping RGB nodata alone can merge independent band masks. Collapse the
    # source masks first, then warp the resulting one-bit validity raster.
    with TemporaryDirectory(dir=scratch, prefix=".source-valid-") as directory:
        path = Path(directory) / "valid.tif"
        with rasterio.open(path, "w", driver="GTiff", count=1, dtype="uint8", nodata=0,
                           width=after.width, height=after.height, crs=after.crs, transform=after.transform,
                           tiled=True, compress="deflate", nbits=1, BIGTIFF="IF_SAFER") as validity:
            for _, window in validity.block_windows(1):
                validity.write(band_validity(after, bands, window).astype(np.uint8), 1, window=window)
        with rasterio.open(path) as validity, warp_to_grid(validity, before, nodata=0) as warped:
            yield lambda window: warped.read(1, window=window) == 1


def validate_alignment(originals, aligned, bands, scratch):
    before, after = originals
    periods = ("before", "after")
    for source, dataset in zip(periods, aligned):
        checks = tuple(field for field, matches in (
            ("driver", dataset.driver == "GTiff"), ("bands", max(bands) <= dataset.count),
            ("crs", _same_crs(dataset, before)), ("transform", dataset.transform == before.transform),
            ("resolution", dataset.res == before.res), ("shape", dataset.shape == before.shape),
        ) if not matches)
        if checks:
            raise AlignmentValidationError("对齐影像的 CRS、仿射变换、像素尺寸、行列数或格式与前期原始网格不一致",
                                           source=source, checks=checks)

    has_common = False
    with after_validity_on_first_grid(before, after, bands, scratch) as after_valid:
        for _, window in aligned[0].block_windows(1):
            expected_before = band_validity(before, bands, window)
            expected_after = after_valid(window)
            common = expected_before & expected_after
            for source, expected, dataset in zip(periods, (expected_before, expected_after), aligned):
                prepared_mask = band_validity(dataset, bands, window)
                checks = tuple(field for field, mismatches in (
                    ("mask_expanded", np.any(prepared_mask & ~expected)),
                    ("mask_common_missing", np.any(common & ~prepared_mask)),
                ) if mismatches)
                if checks:
                    raise AlignmentValidationError("包返回的有效掩膜与原始影像共同有效范围不一致",
                                                   source=source, checks=checks)
            has_common |= bool(common.any())
    if not has_common:
        raise NoCommonValidPixelsError(ALIGNMENT_FAILURES[NoCommonValidPixelsError][2])
