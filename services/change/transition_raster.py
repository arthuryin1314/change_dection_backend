"""Read the two classification rasters on the saved change analysis grid."""

from collections.abc import Iterator
from contextlib import ExitStack, contextmanager
from functools import lru_cache
from math import isfinite
from pathlib import Path

import numpy as np
import rasterio
from pyproj import CRS, Transformer
from pyproj.exceptions import ProjError
from rasterio.io import DatasetReader
from rasterio.windows import Window

from schemas.change.errors import RESULT_CONTRACT_BROKEN, SPATIAL_METADATA_UNAVAILABLE
from utils.gis.classification_result_lock import classification_raster_read_lock
from utils.gis.classification_storage import RasterGrid
from utils.gis.gdal_cache import bounded_gdal_cache


CLASS_COUNT = 6
TRANSITION_COUNT = CLASS_COUNT ** 2
NO_COMMON_PIXEL = TRANSITION_COUNT
NODATA_VALUE = 255

_DIAGONAL = np.arange(0, TRANSITION_COUNT, CLASS_COUNT + 1)
_MAP_CODES = np.arange(TRANSITION_COUNT + 1, dtype=np.uint8)
_MAP_CODES[_DIAGONAL] = _MAP_CODES[NO_COMMON_PIXEL] = NODATA_VALUE


ALIGNMENT_MESSAGE = "两张影像无法对齐。请核对坐标系和地理范围，或换用能对齐的影像。"
CLASSIFICATION_LOCATION_MESSAGE = "的分类图缺少可用的定位信息，无法计算变化面积。请联系开发人员。"


class TransitionMatrixError(ValueError):
    def __init__(self, error_code: str, message: str, *, public_message: str | None = None):
        super().__init__(message)
        self.error_code = error_code
        self.public_message = public_message


def same_crs(before, after) -> bool:
    return CRS.from_user_input(before) == CRS.from_user_input(after)


ClassificationSources = tuple[DatasetReader, DatasetReader, DatasetReader, DatasetReader]


@contextmanager
def open_classification_sources(paths: tuple[str | Path, ...]) -> Iterator[ClassificationSources]:
    with classification_raster_read_lock(*paths, timeout_seconds=2), bounded_gdal_cache(), ExitStack() as stack:
        before_classes, before_valid, after_classes, after_valid = (
            stack.enter_context(rasterio.open(path)) for path in paths
        )
        yield before_classes, before_valid, after_classes, after_valid


def _encode_transition(before_classes: np.ndarray, before_valid: np.ndarray,
                       after_classes: np.ndarray, after_valid: np.ndarray) -> np.ndarray:
    if before_valid.max() > 1 or after_valid.max() > 1:
        raise TransitionMatrixError(
            RESULT_CONTRACT_BROKEN,
            "有效掩膜必须只包含 0/1",
            public_message="分类结果的有效区域数据异常，无法完成对比。请联系开发人员。",
        )
    common = np.logical_and(before_valid, after_valid)
    if (
        (before_classes.max() >= CLASS_COUNT or after_classes.max() >= CLASS_COUNT)
        and np.any(common & ((before_classes >= CLASS_COUNT) | (after_classes >= CLASS_COUNT)))
    ):
        raise TransitionMatrixError(
            RESULT_CONTRACT_BROKEN,
            "类别编号必须在 0-5 之间",
            public_message="分类结果的地物类别数据异常，无法完成对比。请联系开发人员。",
        )

    codes = before_classes * CLASS_COUNT
    codes += after_classes
    np.copyto(codes, NO_COMMON_PIXEL, where=~common)
    return codes


def map_transition_codes(codes: np.ndarray) -> np.ndarray:
    return np.take(_MAP_CODES, codes)


class TransitionRaster:
    def __init__(self, sources: ClassificationSources, grid: RasterGrid,
                 before_window: list[int] | None, after_window: list[int] | None):
        before_classes, before_valid, after_classes, after_valid = sources
        self.before = AlignedClassification(before_classes, before_valid, grid, before_window)
        self.after = AlignedClassification(after_classes, after_valid, grid, after_window)

    def read_codes(self, window: Window) -> np.ndarray:
        before_classes, before_valid = self.before.read(window)
        after_classes, after_valid = self.after.read(window)
        return _encode_transition(before_classes, before_valid, after_classes, after_valid)


class AlignedClassification:
    def __init__(self, classes: DatasetReader, valid: DatasetReader, grid: RasterGrid,
                 direct_window: list[int] | None = None):
        self.classes = classes
        self.valid = valid
        self.grid = grid
        self.offset = (direct_window[0], direct_window[1]) if direct_window is not None else None
        self.samples: tuple[np.ndarray, np.ndarray] | None = None
        self.transformer: Transformer | None = None
        if self.offset is not None:
            return
        source, target = classes.transform, grid.transform
        if same_crs(grid.crs, classes.crs):
            if target.b == target.d == source.b == source.d == 0:
                inverse = ~source
                columns = _sample_axis(grid.width, classes.width, target.a, target.c, inverse.a, inverse.c)
                rows = _sample_axis(grid.height, classes.height, target.e, target.f, inverse.e, inverse.f)
                self.samples = (rows, columns)
                if _contiguous(rows) and _contiguous(columns):
                    self.offset = (int(columns[0]), int(rows[0]))
        else:
            try:
                self.transformer = _coordinate_transformer(
                    CRS.from_user_input(grid.crs).to_wkt(),
                    CRS.from_user_input(classes.crs).to_wkt(),
                )
            except ProjError as exc:
                raise _coordinate_error() from exc

    def read(self, window: Window) -> tuple[np.ndarray, np.ndarray]:
        if self.offset is not None:
            col, row = self.offset
            source_window = Window(col + window.col_off, row + window.row_off, window.width, window.height)
            return self.classes.read(1, window=source_window), self.valid.read(1, window=source_window)
        if self.samples is not None:
            return self._read_separable(window)
        return _read_general(self.classes, self.valid, self.grid, window, self.transformer)

    def _read_separable(self, window: Window) -> tuple[np.ndarray, np.ndarray]:
        assert self.samples is not None
        row_samples, column_samples = self.samples
        row_off, col_off = int(window.row_off), int(window.col_off)
        height, width = int(window.height), int(window.width)
        rows = row_samples[row_off:row_off + height]
        columns = column_samples[col_off:col_off + width]
        valid_rows = np.flatnonzero(rows >= 0)
        valid_columns = np.flatnonzero(columns >= 0)
        if not valid_rows.size or not valid_columns.size:
            return np.zeros((height, width), dtype=np.uint8), np.zeros((height, width), dtype=np.uint8)

        first_row, last_row = valid_rows[0], valid_rows[-1] + 1
        first_col, last_col = valid_columns[0], valid_columns[-1] + 1
        rows = rows[first_row:last_row]
        columns = columns[first_col:last_col]
        source_row, source_col = int(rows.min()), int(columns.min())
        source_window = Window(
            source_col, source_row,
            int(columns.max()) - source_col + 1, int(rows.max()) - source_row + 1,
        )
        rows = rows - source_row
        columns = columns - source_col
        classes = _gather_samples(self.classes.read(1, window=source_window), rows, columns)
        valid = _gather_samples(self.valid.read(1, window=source_window), rows, columns)
        if classes.shape == (height, width):
            return classes, valid
        aligned_classes = np.zeros((height, width), dtype=np.uint8)
        aligned_valid = np.zeros((height, width), dtype=np.uint8)
        aligned_classes[first_row:last_row, first_col:last_col] = classes
        aligned_valid[first_row:last_row, first_col:last_col] = valid
        return aligned_classes, aligned_valid


def _gather_samples(values: np.ndarray, rows: np.ndarray, columns: np.ndarray) -> np.ndarray:
    # Gathering complete rows is faster when their width is close to the output width.
    if values.shape[1] <= 2 * columns.size:
        return values[rows][:, columns]
    return values[np.ix_(rows, columns)]


def _sample_axis(length: int, source_length: int, scale: float, origin: float,
                 inverse_scale: float, inverse_origin: float) -> np.ndarray:
    # Keep both affine operations separate and in the original order. Combining
    # them changes rounding at source pixel boundaries.
    target = scale * (np.arange(length, dtype=np.float64) + 0.5) + origin
    source = inverse_scale * target + inverse_origin
    inside = (source >= 0) & (source < source_length)
    indices = np.full(length, -1, dtype=np.intp)
    indices[inside] = np.floor(source[inside]).astype(np.intp)
    return indices


def _contiguous(indices: np.ndarray) -> bool:
    return bool(indices[0] >= 0 and np.all(np.diff(indices) == 1))


@lru_cache(maxsize=8)
def _coordinate_transformer(source_wkt: str, target_wkt: str):
    return Transformer.from_crs(source_wkt, target_wkt, always_xy=True)


def _coordinate_error() -> TransitionMatrixError:
    return TransitionMatrixError(
        SPATIAL_METADATA_UNAVAILABLE,
        "分析网格无法转换到源栅格坐标系",
        public_message=ALIGNMENT_MESSAGE,
    )


def _read_general(classes, valid, grid: RasterGrid, window: Window, transformer: Transformer | None):
    height = int(window.height)
    width = int(window.width)
    columns = np.arange(window.col_off, window.col_off + width, dtype=np.float64) + 0.5
    rows = np.arange(window.row_off, window.row_off + height, dtype=np.float64) + 0.5
    target_columns, target_rows = np.meshgrid(columns, rows)
    transform = grid.transform
    target_x = (
        transform.a * target_columns
        + transform.b * target_rows
        + transform.c
    )
    target_y = (
        transform.d * target_columns
        + transform.e * target_rows
        + transform.f
    )
    try:
        if transformer is None:
            source_x, source_y = target_x, target_y
        elif target_x.size == 1:
            source_x, source_y = transformer.transform(float(target_x[0, 0]), float(target_y[0, 0]))
        else:
            source_x, source_y = transformer.transform(target_x.ravel(), target_y.ravel())
    except ProjError as exc:
        raise _coordinate_error() from exc
    source_x = np.asarray(source_x).reshape(height, width)
    source_y = np.asarray(source_y).reshape(height, width)
    inverse = ~classes.transform
    source_columns = inverse.a * source_x + inverse.b * source_y + inverse.c
    source_rows = inverse.d * source_x + inverse.e * source_y + inverse.f
    finite = np.isfinite(source_columns) & np.isfinite(source_rows)
    source_column_indices = np.zeros((height, width), dtype=np.int64)
    source_row_indices = np.zeros((height, width), dtype=np.int64)
    source_column_indices[finite] = np.floor(source_columns[finite]).astype(np.int64)
    source_row_indices[finite] = np.floor(source_rows[finite]).astype(np.int64)
    inside = (
        finite
        & (source_column_indices >= 0)
        & (source_column_indices < classes.width)
        & (source_row_indices >= 0)
        & (source_row_indices < classes.height)
    )
    aligned_classes = np.zeros((height, width), dtype=np.uint8)
    aligned_valid = np.zeros((height, width), dtype=np.uint8)
    if not np.any(inside):
        return aligned_classes, aligned_valid

    first_column = int(source_column_indices[inside].min())
    last_column = int(source_column_indices[inside].max())
    first_row = int(source_row_indices[inside].min())
    last_row = int(source_row_indices[inside].max())
    source_window = Window(
        first_column,
        first_row,
        last_column - first_column + 1,
        last_row - first_row + 1,
    )
    source_classes = classes.read(1, window=source_window)
    source_valid = valid.read(1, window=source_window)
    local_rows = source_row_indices[inside] - first_row
    local_columns = source_column_indices[inside] - first_column
    aligned_classes[inside] = source_classes[local_rows, local_columns]
    aligned_valid[inside] = source_valid[local_rows, local_columns]
    return aligned_classes, aligned_valid


def require_raster_contract(classes, valid, label: str) -> None:
    if classes.crs is None or valid.crs is None:
        raise TransitionMatrixError(
            SPATIAL_METADATA_UNAVAILABLE,
            f"{label}类别栅格或有效掩膜缺少坐标系",
            public_message=label + CLASSIFICATION_LOCATION_MESSAGE,
        )
    transform_values = (*classes.transform[:6], *valid.transform[:6])
    if not all(isfinite(value) for value in transform_values):
        raise TransitionMatrixError(
            SPATIAL_METADATA_UNAVAILABLE,
            f"{label}类别栅格或有效掩膜的空间变换不可用",
            public_message=label + CLASSIFICATION_LOCATION_MESSAGE,
        )
    for transform in (classes.transform, valid.transform):
        if transform.a * transform.e - transform.b * transform.d == 0:
            raise TransitionMatrixError(
                SPATIAL_METADATA_UNAVAILABLE,
                f"{label}类别栅格或有效掩膜的空间变换不可逆",
                public_message=label + CLASSIFICATION_LOCATION_MESSAGE,
            )
    if (
        classes.count != 1
        or valid.count != 1
        or classes.dtypes != ("uint8",)
        or valid.dtypes != ("uint8",)
        or classes.width != valid.width
        or classes.height != valid.height
        or not same_crs(classes.crs, valid.crs)
        or classes.transform != valid.transform
    ):
        raise TransitionMatrixError(
            RESULT_CONTRACT_BROKEN,
            f"{label}类别栅格与有效掩膜的空间网格或数据类型不一致",
            public_message=f"{label}的分类图与有效区域文件不匹配，无法进行对比。请联系开发人员。",
        )
