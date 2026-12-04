"""Persist the self-contained GeoTIFF checked by the inference runtime."""

from __future__ import annotations

import os
from io import BytesIO
from pathlib import Path
import shutil
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING

from affine import Affine
import numpy as np
from PIL import Image
import rasterio
from rasterio.enums import MaskFlags
from rasterio.errors import RasterioError

from rs_runner.alignment import ALIGNMENT_FAILURES, NoCommonValidPixelsError
from utils.classification_storage import RasterGrid, crs_matches_grid
from utils.content_hash import resolve_content_sha256


if TYPE_CHECKING:
    from models.binary_change_results import BinaryArtifactMetadata


class BinaryArtifactError(ValueError):
    """The binary output cannot be saved as one verifiable GeoTIFF."""


def binary_storage_root() -> Path:
    root = Path(os.environ.get("CHANGE_RESULT_ARTIFACT_DIR", "uploads/change_result_artifacts"))
    return (Path(__file__).resolve().parents[1] / root / "binary-change").resolve()


def binary_artifact_path(root: Path, result_id: str | int) -> Path:
    return root / str(result_id) / "binary.tif"


def _check_raster(path: Path, metadata: BinaryArtifactMetadata) -> None:
    if not path.is_file() or path.is_symlink():
        raise BinaryArtifactError("二值结果文件缺失或不可读")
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
    source: Path, root: Path, result_id: str | int, *, report: dict,
) -> BinaryArtifactMetadata:
    """Atomically publish a raster whose grid and pixels the runtime checked."""
    if not report["valid_pixels"]:
        raise NoCommonValidPixelsError(ALIGNMENT_FAILURES[NoCommonValidPixelsError][2])
    if not source.is_file() or source.is_symlink():
        raise BinaryArtifactError("二值结果文件缺失或不可读")
    height, width = report["shape"]
    target = binary_artifact_path(root, result_id)
    target.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".binary-", dir=target.parent) as directory:
        temporary = Path(directory) / target.name
        shutil.copyfile(source, temporary)
        metadata: BinaryArtifactMetadata = {
            "width": width, "height": height, "crs": report["crs"], "transform": report["transform"],
            "nodata": 255, "valid_pixels": report["valid_pixels"], "sha256": resolve_content_sha256(temporary).sha256,
        }
        if "histogram" in report:
            metadata["changed_pixels"] = report["histogram"].get("1", 0)
        _check_raster(temporary, metadata)
        temporary.replace(target)
    return metadata


def is_binary_artifact_reusable(root: Path, result_id: str | int, metadata: BinaryArtifactMetadata) -> bool:
    path = binary_artifact_path(root, result_id)
    try:
        _check_raster(path, metadata)
        # The runtime decoded every cell before publication. Matching the full
        # file proves the same labels and exact NoData footprint are still there.
        return resolve_content_sha256(path).sha256 == metadata["sha256"]
    except (KeyError, OSError, RasterioError, TypeError, ValueError):
        return False


def count_binary_changes(path: Path) -> int:
    with rasterio.open(path) as raster:
        return sum(
            int(np.count_nonzero(raster.read(1, window=window) == 1))
            for _, window in raster.block_windows(1)
        )


def render_binary_preview(path: Path) -> bytes:
    with rasterio.open(path) as raster:
        scale = min(1.0, 2048 / max(raster.width, raster.height))
        shape = (max(1, round(raster.height * scale)), max(1, round(raster.width * scale)))
        pixels = raster.read(1, out_shape=shape)
    luminance = Image.fromarray((pixels == 1).astype("uint8") * 255)
    alpha = Image.fromarray((pixels != 255).astype("uint8") * 255)
    with BytesIO() as png:
        Image.merge("LA", (luminance, alpha)).save(png, format="PNG")
        return png.getvalue()
