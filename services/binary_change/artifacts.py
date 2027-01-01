"""Persist the self-contained GeoTIFF checked by the inference runtime."""

from __future__ import annotations

from functools import lru_cache
from io import BytesIO
from math import isfinite
from pathlib import Path
import re
import shutil
from stat import S_ISDIR, S_ISREG
from tempfile import TemporaryDirectory
from typing import Literal, NamedTuple

from affine import Affine
import numpy as np
from PIL import Image
from pyproj.exceptions import ProjError
import rasterio
from rasterio.enums import MaskFlags
from rasterio.errors import RasterioError
from rasterio.windows import Window

from models.binary_change_results import BinaryAreaSummary, BinaryArtifactMetadata
from rs_runner.alignment import ALIGNMENT_FAILURES, NoCommonValidPixelsError
from services.change.storage import artifact_root
from utils.gis.classification_storage import RasterGrid, crs_matches_grid
from utils.content_hash import FileIdentity, resolve_content_sha256, resolve_stable_content_sha256
from utils.gis.pixel_area import UnsupportedAreaGridError, pixel_area_at_cells_m2, pixel_area_axis_m2


class BinaryArtifactError(ValueError):
    """The binary output cannot be saved as one verifiable GeoTIFF."""


BinaryRasterStatus = Literal["available", "temporarily_unreadable", "pending_verification", "missing", "corrupt"]


class BinaryRasterInspection(NamedTuple):
    status: BinaryRasterStatus
    path: Path | None = None
    calculated_areas: BinaryAreaSummary | None = None
    identity: FileIdentity | None = None


def binary_storage_root() -> Path:
    backend_root = Path(__file__).resolve().parents[2]
    return (backend_root / artifact_root() / "binary-change").resolve()


def binary_artifact_path(root: Path, result_id: str | int) -> Path:
    return root / str(result_id) / "binary.tif"


def binary_cleanup_directory(result_id: str) -> Path:
    if not re.fullmatch(r"[0-9a-fA-F]{32}", result_id):
        raise ValueError("非法二值变化检测结果 ID")
    return binary_storage_root() / result_id


def check_binary_raster(path: Path, metadata: BinaryArtifactMetadata) -> None:
    grid = RasterGrid(metadata["width"], metadata["height"], metadata["crs"], Affine(*metadata["transform"]))
    if not 0 < metadata["valid_pixels"] <= grid.width * grid.height or metadata["nodata"] != 255:
        raise BinaryArtifactError("二值结果的有效像素元数据不符合契约")
    with rasterio.open(path) as dataset:
        if ((dataset.driver, dataset.width, dataset.height, dataset.transform, dataset.count, dataset.dtypes,
             dataset.nodata) != ("GTiff", grid.width, grid.height, grid.transform, 1, ("uint8",), metadata["nodata"])
                or not crs_matches_grid(dataset.crs, grid)):
            raise BinaryArtifactError("二值结果的网格或像素格式与已校验的元数据不一致")
        if dataset.mask_flag_enums != ([MaskFlags.nodata],) or len(dataset.files) != 1:
            raise BinaryArtifactError("二值结果必须只用 GeoTIFF 的 NoData 像素标记无效范围")


def persist_binary_artifact(
    source: Path, root: Path, result_id: str | int, *, report: dict, attempt_name: str | None = None,
) -> BinaryArtifactMetadata:
    """Atomically publish a raster whose grid and pixels the runtime checked."""
    if not report["valid_pixels"]:
        raise NoCommonValidPixelsError(ALIGNMENT_FAILURES[NoCommonValidPixelsError][2])
    if not source.is_file() or source.is_symlink():
        raise BinaryArtifactError("二值结果文件缺失或不可读")
    target = binary_artifact_path(root, result_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    prefix, suffix = (f".{attempt_name}.", ".tmp") if attempt_name else (".binary-", "")
    with TemporaryDirectory(prefix=prefix, suffix=suffix, dir=target.parent) as directory:
        temporary = Path(directory) / target.name
        shutil.copyfile(source, temporary)
        metadata = _binary_metadata(temporary, report, resolve_content_sha256(temporary).sha256)
        temporary.replace(target)
    return metadata


def _binary_metadata(path: Path, report: dict, sha256: str) -> BinaryArtifactMetadata:
    height, width = report["shape"]
    metadata: BinaryArtifactMetadata = {
        "width": width, "height": height, "crs": report["crs"], "transform": report["transform"],
        "nodata": 255, "valid_pixels": report["valid_pixels"], "sha256": sha256,
    }
    check_binary_raster(path, metadata)
    metadata["areas"] = summarize_binary_areas(path, sha256)
    return metadata


def reuse_binary_artifact(source: Path, target: Path, *, report: dict) -> BinaryArtifactMetadata:
    expected = resolve_content_sha256(source).sha256
    if target.is_symlink() or resolve_content_sha256(target).sha256 != expected:
        raise BinaryArtifactError("已落盘二值成果与原推理产物不一致")
    return _binary_metadata(target, report, expected)


def inspect_binary_artifact(
    path: Path, metadata: BinaryArtifactMetadata | None, *, read_areas: bool = False,
) -> BinaryRasterInspection:
    try:
        if not S_ISREG(path.lstat().st_mode):
            return BinaryRasterInspection("corrupt")
    except FileNotFoundError:
        # A missing or inaccessible storage root cannot confirm that an individual result is gone.
        try:
            root_accessible = S_ISDIR(path.parent.parent.stat().st_mode)
        except OSError:
            root_accessible = False
        return BinaryRasterInspection("missing" if root_accessible else "temporarily_unreadable")
    except OSError:
        return BinaryRasterInspection("temporarily_unreadable")

    if metadata is None or not BinaryArtifactMetadata.__required_keys__ <= metadata.keys():
        return BinaryRasterInspection("pending_verification")
    try:
        # Native file access detects sharing violations and I/O errors before any GDAL checks.
        # A stable digest pins these bytes to the published labels and validity footprint.
        digest, identity = resolve_stable_content_sha256(path)
        if digest != metadata["sha256"]:
            return BinaryRasterInspection("corrupt")
        check_binary_raster(path, metadata)
        areas = summarize_binary_areas(path, digest) if read_areas else None
        if FileIdentity.from_path(path) != identity:
            return BinaryRasterInspection("temporarily_unreadable")
    except OSError:
        return BinaryRasterInspection("temporarily_unreadable")
    except BinaryArtifactError:
        return BinaryRasterInspection("corrupt")
    except (KeyError, RasterioError, TypeError, ValueError):
        return BinaryRasterInspection("pending_verification")
    return BinaryRasterInspection("available", path, areas, identity)


def _binary_area_axis(raster, crs):
    try:
        # Web Mercator has constant longitude increments along unrotated rows.
        # Its ground scale changes by latitude, so measure one cell per row.
        if raster.crs.to_epsg() == 3857 and raster.transform.b == raster.transform.d == 0:
            rows = np.arange(raster.height)
            return "row", pixel_area_at_cells_m2(crs, raster.transform, rows, np.zeros_like(rows))
        return pixel_area_axis_m2(crs, raster.transform, raster.shape)
    except (ProjError, UnsupportedAreaGridError):
        return None


@lru_cache(maxsize=64)
def summarize_binary_areas(path: Path, sha256: str) -> BinaryAreaSummary:
    """Summarize the saved raster; its verified hash keys the read-only cache."""
    changed_pixels = 0
    changed_area = 0.0
    valid_area: float | None = 0.0
    with rasterio.open(path) as raster:
        crs = raster.crs.to_wkt()
        area_axis = _binary_area_axis(raster, crs)
        if area_axis is not None:
            axis, areas = area_axis
            change_counts = np.zeros(areas.size, dtype=np.int64)
            valid_counts = np.zeros_like(change_counts)
        # Bounded row groups also avoid thousands of reads from stripped TIFFs.
        rows_per_window = max(1, 1_048_576 // raster.width)
        for row_off in range(0, raster.height, rows_per_window):
            height = min(rows_per_window, raster.height - row_off)
            window = Window(0, row_off, raster.width, height)
            pixels = raster.read(1, window=window)
            changed = pixels == 1
            valid = (pixels == 0) | changed
            if area_axis is not None:
                if axis == "column":
                    change_counts += changed.sum(axis=0)
                    valid_counts += valid.sum(axis=0)
                else:
                    change_counts[row_off : row_off + height] = changed.sum(axis=1)
                    valid_counts[row_off : row_off + height] = valid.sum(axis=1)
                continue
            changed_pixels += int(changed.sum())
            if valid_area is None:
                continue
            rows, cols = np.nonzero(valid)
            try:
                weights = pixel_area_at_cells_m2(crs, raster.transform, rows + row_off, cols)
            except (ProjError, UnsupportedAreaGridError):
                valid_area = None
            else:
                changed_area += float(weights[changed[rows, cols]].sum())
                valid_area += float(weights.sum())
        if area_axis is not None:
            changed_pixels = int(change_counts.sum())
            changed_area = float(change_counts @ areas)
            valid_area = float(valid_counts @ areas)
    if valid_area is None or not isfinite(valid_area) or valid_area <= 0:
        return {"changed_pixels": changed_pixels, "changed_area_m2": None, "valid_area_m2": None, "change_ratio": None}
    return {
        "changed_pixels": changed_pixels,
        "changed_area_m2": changed_area,
        "valid_area_m2": valid_area,
        "change_ratio": changed_area / valid_area,
    }


def render_binary_preview(path: Path, *, nodata_gray: int | None = None) -> bytes:
    with rasterio.open(path) as raster:
        scale = min(1.0, 2048 / max(raster.width, raster.height))
        shape = (max(1, round(raster.height * scale)), max(1, round(raster.width * scale)))
        pixels = raster.read(1, out_shape=shape)
    luminance = (pixels == 1).astype("uint8") * 255
    if nodata_gray is None:
        alpha = Image.fromarray((pixels != 255).astype("uint8") * 255)
        image = Image.merge("LA", (Image.fromarray(luminance), alpha))
    else:
        luminance[pixels == 255] = nodata_gray
        image = Image.fromarray(luminance)
    with BytesIO() as png:
        image.save(png, format="PNG")
        return png.getvalue()
