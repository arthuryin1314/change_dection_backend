"""Persistent artifacts for a completed change analysis.

The transition GeoTIFF is the lossless, full analysis-grid representation.  The
PNG is only a display derivative and must never be used for statistics.
"""

import json
import shutil
from collections.abc import Callable, Sequence
from contextlib import ExitStack, contextmanager
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

import numpy as np
import rasterio
from PIL import Image
from rasterio.windows import Window

from schemas.model.classification import (
    CLASSIFICATION_SCHEME_VERSION,
    CLASS_NAMES,
)
from services.change.errors import ChangeResultError
from schemas.change.status import SUCCEEDED
from services.change.storage import artifact_root, resolve_artifact_file
from utils.gis.classification_render import CLASS_COLORS
from utils.gis.classification_storage import RasterGrid, dataset_matches_grid
from services.change.transition_raster import (
    CLASS_COUNT,
    NODATA_VALUE as NODATA_VALUE,
    TransitionRaster,
    map_transition_codes,
    open_classification_sources,
)
from services.resource.files import snapshot_file


ARTIFACT_VERSION = "change-artifacts-v1"
VERIFICATION_VERSION = 1
MAX_VISUAL_EDGE = 1600
TRANSITION_TILE_EDGE = 256
TRANSITION_WINDOW_WIDTH = TRANSITION_TILE_EDGE * 4
ARTIFACT_FILES = {
    "transition_geotiff": ("transition.tif", "image/tiff"),
    "visualization_png": ("visualization.png", "image/png"),
    "legend": ("legend.json", "application/json"),
}


def deletion_files(result_ids: Sequence[int]):
    files = []
    for result_id in result_ids:
        for filename, _ in ARTIFACT_FILES.values():
            path = resolve_artifact_file(result_id, filename)
            if path is not None and (identity := snapshot_file(path)) is not None:
                files.append((result_id, filename, identity))
    return files

# A stable color table for the 30 directed, non-diagonal transitions.  The
# diagonal is intentionally absent because unchanged pixels are not artifacts.
_TRANSITION_COLORS = {
    code: tuple(int(channel) for channel in color)
    for code, color in {
        1: (230, 25, 75),
        2: (60, 180, 75),
        3: (255, 225, 25),
        4: (0, 130, 200),
        5: (245, 130, 48),
        6: (145, 30, 180),
        8: (70, 240, 240),
        9: (240, 50, 230),
        10: (210, 245, 60),
        11: (250, 190, 190),
        12: (0, 128, 128),
        13: (230, 190, 255),
        15: (255, 250, 200),
        16: (128, 0, 0),
        17: (170, 255, 195),
        18: (128, 128, 0),
        19: (255, 215, 180),
        20: (0, 0, 128),
        22: (255, 255, 255),
        23: (100, 100, 100),
        24: (40, 40, 40),
        25: (180, 180, 180),
        26: (80, 80, 80),
        27: (200, 100, 100),
        29: (100, 100, 200),
        30: (200, 200, 100),
        31: (100, 200, 200),
        32: (200, 100, 200),
        33: (150, 150, 50),
        34: (50, 150, 150),
    }.items()
}


_TRANSITION_RGBA = np.zeros((NODATA_VALUE + 1, 4), dtype=np.uint8)
for _code, _color in _TRANSITION_COLORS.items():
    _TRANSITION_RGBA[_code] = (*_color, 255)


class ChangeArtifactVerificationError(RuntimeError):
    def __init__(self, message: str, *missing_items: str):
        super().__init__(message)
        self.missing_items = list(missing_items)


class UnverifiedChangeArtifacts(ChangeArtifactVerificationError):
    pass


class InvalidChangeArtifacts(ChangeArtifactVerificationError):
    pass


def vector_source_artifact_metadata(metadata: dict | None) -> dict | None:
    """Keep the source key of already-generated vector exports across file verification and repair."""
    if metadata is None:
        return None
    if "vector_source_metadata" in metadata:
        return metadata["vector_source_metadata"]
    return {
        key: {field: value for field, value in item.items() if field not in {"sha256", "size_bytes", "mtime_ns"}}
        if key in ARTIFACT_FILES and isinstance(item, dict) else item
        for key, item in metadata.items()
        if key not in {"verification_version", "source_version", "transition_pixel_counts", "verified_from_source_key"}
    }


def inspect_artifact_files(result_id: int, metadata: dict | None) -> dict[str, str]:
    """Check registered file availability without decoding rasters or holding a database connection."""
    directory = artifact_root() / str(result_id)
    statuses = {}
    for kind, (filename, _) in ARTIFACT_FILES.items():
        item = metadata.get(kind) if isinstance(metadata, dict) else None
        try:
            path = resolve_artifact_file(result_id, filename)
            if path is None:
                directory.parent.stat()
                status = "MISSING"
            elif not isinstance(item, dict) or item.get("filename") != filename:
                status = "UNVERIFIED"
            elif isinstance(item.get("sha256"), str):
                info = path.stat()
                status = "AVAILABLE" if (
                    info.st_size == item.get("size_bytes") and info.st_mtime_ns == item.get("mtime_ns")
                ) else "CHANGED"
            else:
                status = _inspect_legacy_artifact(path, kind, metadata.get("artifact_version"))
        except OSError:
            status = "UNREADABLE"
        statuses[filename] = status
    return statuses


def _inspect_legacy_artifact(path: Path, kind: str, version: str | None) -> str:
    try:
        if kind == "legend":
            read_artifact_legend(path)
        else:
            with path.open("rb") as stream:
                if kind == "transition_geotiff":
                    if stream.read(4) not in (b"II*\0", b"MM\0*", b"II+\0", b"MM\0+"):
                        return "CHANGED"
                elif stream.read(8) != b"\x89PNG\r\n\x1a\n":
                    return "CHANGED"
    except ValueError:
        return "CHANGED"
    return "AVAILABLE" if version == ARTIFACT_VERSION else "UNVERIFIED"


def resolve_saved_artifact(result_id: int, metadata, kind: str) -> Path:
    filename, _ = ARTIFACT_FILES[kind]
    item = metadata.get(kind) if isinstance(metadata, dict) else None
    path = resolve_artifact_file(result_id, filename) if isinstance(item, dict) and item.get("filename") == filename else None
    if path is None:
        raise ChangeResultError(404, "找不到所选成果，请返回任务结果查看可用文件", {
            "error_code": "ARTIFACT_UNAVAILABLE", "status": SUCCEEDED, "result_id": result_id,
            "missing_items": [filename], "actions": ["check_result"],
        })
    return path


def read_artifact_legend(path: Path) -> dict:
    legend = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(legend, dict):
        raise ValueError("图例必须是 JSON 对象")
    classes, transitions = legend.get("classes", []), legend.get("transitions")
    if not isinstance(classes, list) or not isinstance(transitions, list):
        raise ValueError("图例地类或转移列表格式无效")
    for item in classes:
        if not isinstance(item, dict) or type(item.get("id")) is not int or not isinstance(item.get("name"), str):
            raise ValueError("图例地类格式无效")
    for item in transitions:
        code = item.get("code") if isinstance(item, dict) else None
        if type(code) is not int or code not in _TRANSITION_COLORS:
            raise ValueError("图例转移编码无效")
        for period in ("before", "after"):
            source = item.get(period)
            if source is not None and not isinstance(source, dict):
                raise ValueError("图例转移地类格式无效")
    return legend


def read_artifact_visualization(path: Path) -> Image.Image:
    with Image.open(path, formats=["PNG"]) as source:
        return source.copy()


@contextmanager
def open_transition_raster(path: Path, grid: RasterGrid | None):
    with rasterio.open(path) as raster:
        if raster.driver != "GTiff" or raster.crs is None or raster.dtypes != ("uint8",) or raster.nodata != NODATA_VALUE:
            raise ValueError("转移栅格空间信息或格式无效")
        if grid is not None and not dataset_matches_grid(raster, grid):
            raise ValueError("转移栅格与已保存的空间网格不一致")
        yield raster


def _hex(color: tuple[int, int, int]) -> str:
    return "#%02x%02x%02x" % color


def _windows(result):
    for row_off in range(0, result.grid.height, TRANSITION_TILE_EDGE):
        height = min(TRANSITION_TILE_EDGE, result.grid.height - row_off)
        for col_off in range(0, result.grid.width, TRANSITION_WINDOW_WIDTH):
            width = min(TRANSITION_WINDOW_WIDTH, result.grid.width - col_off)
            yield row_off, col_off, height, width


def _legend(actual_codes: list[int]) -> dict:
    classes = []
    for class_id, name in enumerate(CLASS_NAMES):
        color = tuple(int(channel) for channel in CLASS_COLORS[class_id])
        classes.append({"id": class_id, "name": name, "color": _hex(color)})
    transitions = []
    for code in actual_codes:
        before_id, after_id = divmod(code, CLASS_COUNT)
        color = _TRANSITION_COLORS[code]
        transitions.append(
            {
                "code": code,
                "before": classes[before_id],
                "after": classes[after_id],
                "color": _hex(color),
            }
        )
    return {
        "artifact_version": ARTIFACT_VERSION,
        "classification_scheme_version": CLASSIFICATION_SCHEME_VERSION,
        "encoding": {
            "formula": "before_id * 6 + after_id",
            "class_count": CLASS_COUNT,
        },
        "nodata_value": NODATA_VALUE,
        "classes": classes,
        "transitions": transitions,
    }


def render_artifact_visualization(transition_path: Path) -> Image.Image:
    with rasterio.open(transition_path) as dataset:
        width, height = artifact_preview_size(dataset.width, dataset.height)
        values = dataset.read(
            1,
            out_shape=(height, width),
            resampling=rasterio.enums.Resampling.nearest,
        )
    rgba = _TRANSITION_RGBA[values]
    return Image.fromarray(rgba, mode="RGBA")


def artifact_preview_size(width: int, height: int) -> tuple[int, int]:
    scale = min(1.0, MAX_VISUAL_EDGE / max(width, height))
    return max(1, round(width * scale)), max(1, round(height * scale))


def write_change_artifacts(
    *,
    before_classes_path: str | Path,
    before_valid_mask_path: str | Path,
    after_classes_path: str | Path,
    after_valid_mask_path: str | Path,
    result,
    storage_root: str | Path,
    result_id: str | int,
) -> dict:
    """Atomically publish transition.tif, visualization.png and legend.json."""
    root = Path(storage_root)
    final_directory = root / str(result_id)
    temporary_directory = root / f".{result_id}.{uuid4().hex}.tmp"
    if final_directory.exists():
        raise FileExistsError(f"变化结果 artifact 目录已存在: {result_id}")
    root.mkdir(parents=True, exist_ok=True)
    temporary_directory.mkdir()
    try:
        transition_path = temporary_directory / "transition.tif"
        source_paths = (
            before_classes_path,
            before_valid_mask_path,
            after_classes_path,
            after_valid_mask_path,
        )
        with open_classification_sources(source_paths) as sources:
            write_transition_raster(transition_path, result, sources)

        visualization_path = temporary_directory / "visualization.png"
        with render_artifact_visualization(transition_path) as visualization:
            visual_width, visual_height = visualization.size
            visualization.save(visualization_path, format="PNG", optimize=True)
            verify_artifact_visualization(visualization_path, visualization)
        legend_path = temporary_directory / "legend.json"
        legend = build_result_legend(result)
        legend_path.write_text(
            json.dumps(legend, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        verify_artifact_legend(legend_path, legend)
        temporary_directory.replace(final_directory)
    except BaseException:
        shutil.rmtree(temporary_directory, ignore_errors=True)
        raise

    return artifact_layout_metadata(result, visual_width, visual_height)


def write_transition_raster(path: Path, result, sources, checkpoint: Callable[[], None] | None = None) -> None:
    profile = {
        "driver": "GTiff",
        "width": result.grid.width,
        "height": result.grid.height,
        "count": 1,
        "dtype": "uint8",
        "crs": result.grid.crs,
        "transform": result.grid.transform,
        "nodata": NODATA_VALUE,
        "compress": "deflate",
        "tiled": True,
        "blockxsize": TRANSITION_TILE_EDGE,
        "blockysize": TRANSITION_TILE_EDGE,
        "num_threads": 2,
        "BIGTIFF": "IF_SAFER",
    }
    source = TransitionRaster(sources, result.grid, result.before_window, result.after_window)
    expected_pixels = sha256()
    counts = np.zeros(256, dtype=np.int64)
    with rasterio.open(path, "w", **profile) as output:
        for row_off, col_off, height, width in _windows(result):
            if checkpoint is not None:
                checkpoint()
            window = Window(col_off, row_off, width, height)
            transition = map_transition_codes(source.read_codes(window))
            output.write(transition, 1, window=window)
            expected_pixels.update(transition.tobytes())
            counts += np.bincount(transition.ravel(), minlength=len(counts))

    _verify_transition_counts(counts, result)
    with open_transition_raster(path, result.grid) as saved:
        written_pixels = sha256()
        for row_off, col_off, height, width in _windows(result):
            if checkpoint is not None:
                checkpoint()
            written_pixels.update(saved.read(1, window=Window(col_off, row_off, width, height)))
        if written_pixels.digest() != expected_pixels.digest():
            raise InvalidChangeArtifacts("保存的转移栅格像元校验失败", "transition.tif")


def _verify_transition_counts(counts: np.ndarray, result) -> None:
    if not np.array_equal(counts[:CLASS_COUNT**2], result.transition_pixel_counts):
        raise InvalidChangeArtifacts("两期识别文件的转移像元数与已保存统计不一致", "transition.tif")


def transition_raster_matches(path: Path, result, sources, checkpoint: Callable[[], None] | None) -> bool:
    with ExitStack() as opened:
        try:
            raster = opened.enter_context(open_transition_raster(path, result.grid))
        except (ValueError, rasterio.errors.RasterioIOError):
            return False
        source = TransitionRaster(sources, result.grid, result.before_window, result.after_window)
        counts = np.zeros(256, dtype=np.int64)
        for row_off, col_off, height, width in _windows(result):
            if checkpoint is not None:
                checkpoint()
            try:
                window = Window(col_off, row_off, width, height)
                saved = raster.read(1, window=window)
            except rasterio.errors.RasterioIOError:
                return False
            expected = map_transition_codes(source.read_codes(window))
            if not np.array_equal(saved, expected):
                return False
            counts += np.bincount(saved.ravel(), minlength=len(counts))
        _verify_transition_counts(counts, result)
        return True


def build_result_legend(result) -> dict:
    return _legend(sorted(code for code in _TRANSITION_COLORS if result.transition_pixel_counts[code] > 0))


def verify_artifact_visualization(path: Path, expected: Image.Image) -> None:
    with Image.open(path, formats=["PNG"]) as saved:
        if saved.mode != expected.mode or saved.size != expected.size or saved.tobytes() != expected.tobytes():
            raise InvalidChangeArtifacts("已保存的缩略图与转移栅格不一致")


def verify_artifact_legend(path: Path, expected: dict) -> None:
    if json.loads(path.read_text(encoding="utf-8")) != expected:
        raise InvalidChangeArtifacts("已保存的转移图例与原任务无法匹配")


def artifact_layout_metadata(result, visual_width: int, visual_height: int) -> dict:
    return {
        "artifact_version": ARTIFACT_VERSION,
        "transition_geotiff": {
            "filename": "transition.tif",
            "media_type": "image/tiff",
            "width": result.grid.width,
            "height": result.grid.height,
            "nodata_value": NODATA_VALUE,
        },
        "visualization_png": {
            "filename": "visualization.png",
            "media_type": "image/png",
            "width": visual_width,
            "height": visual_height,
            "max_edge": MAX_VISUAL_EDGE,
        },
        "legend": {
            "filename": "legend.json",
            "media_type": "application/json",
        },
    }


def remove_change_artifacts(storage_root: str | Path, result_id: str | int) -> None:
    root = Path(storage_root).resolve()
    target = (Path(storage_root) / str(result_id)).resolve()
    if target.parent != root:
        raise RuntimeError("变化结果 artifact 目录越出存储根")
    shutil.rmtree(target, ignore_errors=True)
