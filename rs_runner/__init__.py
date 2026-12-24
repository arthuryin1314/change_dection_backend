"""Container-side raster inference contract; never imports a model framework."""

import numpy as np
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import dataclass
import os
from pathlib import Path
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import Protocol, runtime_checkable

import rasterio
from rasterio.windows import Window

from schemas.model.manifest import ModelManifest
from .alignment import (
    ALIGNMENT_FAILURES, AlignmentValidationError, NoCommonValidPixelsError,
    band_validity, check_overlap, validate_alignment,
)


INFERENCE_STARTED_MARKER = ".rs-inference-started"


class AdapterContractError(ValueError):
    """The adapter did not return the declared probability contract."""


class RunnerInputError(ValueError):
    """Inputs do not satisfy the declared raster contract."""


def input_count_error_message(expected: int) -> str:
    return (
        f"平台传入的影像数量与模型要求的 {expected} 幅不符。"
        "请核对 manifest.yml 中的 inputs，若无误，请联系开发人员。"
    )


class SameGridRequiredError(RunnerInputError):
    """A paired package without alignment requires matching input grids."""


PAIRED_INPUT_FAILURES = {
    **ALIGNMENT_FAILURES,
    SameGridRequiredError: (6, "SAME_GRID_REQUIRED", "该模型要求两期影像的网格一致，请选择坐标系、像元大小、行列数和位置都一致的影像"),
}


class AdapterExecutionError(RuntimeError):
    """Model loading or forward execution failed (original error is chained)."""


class Adapter(Protocol):
    def load(self) -> None: ...

    def predict(self, batch: np.ndarray, *additional: np.ndarray) -> np.ndarray: ...


@runtime_checkable
class AligningAdapter(Adapter, Protocol):
    def align_pair(self, inputs: tuple[Path, Path], outputs: tuple[Path, Path], bands: list[int]) -> None: ...


@dataclass(frozen=True)
class RunResult:
    output_path: Path
    valid_pixels: int
    batches: int
    accumulator_bytes: int


def validate_probabilities(value: np.ndarray, shape: tuple[int, int, int, int]) -> np.ndarray:
    """Validate CPU NCHW probabilities, without accepting logits or labels."""
    if not isinstance(value, np.ndarray) or value.shape != shape:
        raise AdapterContractError(f"predict 概率形状必须为 {shape}")
    if not np.issubdtype(value.dtype, np.floating):
        raise AdapterContractError("predict 必须返回浮点概率")
    if not np.isfinite(value).all() or np.any(value < 0) or np.any(value > 1):
        raise AdapterContractError("predict 概率必须有限且在 [0, 1] 内")
    if not np.allclose(value.sum(axis=1), 1, rtol=0, atol=1e-4):
        raise AdapterContractError("predict 类别概率之和必须为 1")
    return value


def change_probabilities(value: np.ndarray, *, change_channel: int) -> np.ndarray:
    """Adapter helper: sigmoid/softmax *probabilities* -> channels [unchanged, changed].

    Apply the network activation in the adapter before calling this helper.
    A single sigmoid channel always describes change; softmax must explicitly
    identify its change channel. Returned channels use identity class_mapping.
    """
    if not isinstance(value, np.ndarray) or value.ndim != 4 or value.shape[1] not in (1, 2):
        raise AdapterContractError("变化概率必须为 N,1,H,W 或 N,2,H,W")
    if type(change_channel) is not int or not 0 <= change_channel < value.shape[1]:
        raise AdapterContractError("必须明确有效的变化通道")
    if value.shape[1] == 1:
        result = np.concatenate((1 - value, value), axis=1)
    else:
        result = value[:, [1 - change_channel, change_channel]]
    return validate_probabilities(result, (value.shape[0], 2, value.shape[2], value.shape[3]))


def _read_tile(dataset, manifest, x, y):
    tile = manifest.tile_size
    width, height = min(tile, dataset.width - x), min(tile, dataset.height - y)
    window = Window(x, y, width, height)
    data = dataset.read(manifest.input_bands, window=window)
    valid = (dataset.read_masks(manifest.input_bands, window=window) > 0).all(axis=0)
    if not np.isfinite(data[:, valid]).all():
        raise RunnerInputError("输入有效像素含 NaN/Inf")
    target_dtype = np.dtype(manifest.input_dtype)
    if np.issubdtype(target_dtype, np.integer):
        limits = np.iinfo(target_dtype)
        values = data[:, valid]
        if np.any(values < limits.min) or np.any(values > limits.max) or np.any(values != np.floor(values)):
            raise RunnerInputError("有效像素不能无损转换为声明的 input_dtype")
    data[:, ~valid] = 0
    # Cast as declared before normalization; never cast normalized values back
    # into integers. Models always receive float32 (or declared float64).
    dtype = np.float64 if manifest.input_dtype == "float64" else np.float32
    with np.errstate(over="ignore", invalid="ignore"):
        normalized = data.astype(manifest.input_dtype).astype(dtype)
        normalized *= manifest.normalization.scale
        normalized += manifest.normalization.offset
    if not np.isfinite(normalized[:, valid]).all():
        raise RunnerInputError("输入数据类型或归一化产生非有限值")
    normalized[:, ~valid] = 0
    padded = np.zeros((len(manifest.input_bands), tile, tile), dtype=dtype)
    padded[:, :height, :width] = normalized
    return padded, valid


def _prepare_pair(stack, datasets, sources, output, adapter, bands):
    check_overlap(*datasets)
    if not isinstance(adapter, AligningAdapter):
        raise AlignmentValidationError("模型包声明 alignment，但缺少 align_pair 入口",
                                       source="pair", checks=("adapter_missing_alignment",))
    output.parent.mkdir(parents=True, exist_ok=True)
    scratch = Path(stack.enter_context(TemporaryDirectory(dir=output.parent, prefix=".alignment-")))
    paths = scratch / "before.tif", scratch / "after.tif"
    try:
        adapter.align_pair((sources[0], sources[1]), paths, bands)
        if any(not path.is_file() or path.is_symlink() for path in paths):
            raise ValueError("未返回两幅对齐影像")
        aligned = [stack.enter_context(rasterio.open(path)) for path in paths]
    except Exception as error:
        raise AlignmentValidationError("模型包未能生成对齐影像，请检查模型包",
                                       source="pair", checks=("aligned_rasters_unavailable",)) from error
    validate_alignment(datasets, aligned, bands, scratch)
    return aligned


def run(
    manifest: ModelManifest, input_paths: list[Path], output_path: Path, adapter: Adapter, *,
    on_inference_started: Callable[[], None] | None = None,
) -> RunResult:
    """Load once, infer aligned tiles, fuse probabilities in one bounded strip.

    The caller owns adapter construction/model configuration. This function
    owns raster handles and temporary output, closing them on every exit.
    It must run in the inference container, never in a Web request.
    """
    if len(input_paths) != manifest.inputs:
        raise RunnerInputError(input_count_error_message(manifest.inputs))
    sources = [Path(path).resolve() for path in input_paths]
    output = Path(output_path).absolute()
    if any(output.resolve() == path or (output.exists() and os.path.samefile(output, path))
           for path in sources):
        raise RunnerInputError("输出不能覆盖输入影像")
    with ExitStack() as stack:
        stack.enter_context(rasterio.Env(GDAL_CACHEMAX=16 * 1024 * 1024))
        datasets = [stack.enter_context(rasterio.open(path)) for path in sources]
        for dataset in datasets:
            if dataset.driver != "GTiff" or dataset.crs is None:
                raise RunnerInputError("输入必须为带 CRS 的 GeoTIFF")
            if max(manifest.input_bands) > dataset.count:
                raise RunnerInputError("input_bands 超出影像波段数")
        source = datasets[0]
        if manifest.alignment is not None:
            datasets = _prepare_pair(stack, datasets, sources, output, adapter, manifest.input_bands)
        elif len(datasets) == 2:
            after = datasets[1]
            if (after.crs, after.transform, after.width, after.height, after.res) != (
                    source.crs, source.transform, source.width, source.height, source.res):
                raise SameGridRequiredError("两期 CRS/transform/像素尺寸/网格必须一致，不自动重采样")
            if not any(np.any(band_validity(source, manifest.input_bands, window)
                              & band_validity(after, manifest.input_bands, window))
                       for _, window in source.block_windows(1)):
                raise NoCommonValidPixelsError(ALIGNMENT_FAILURES[NoCommonValidPixelsError][2])
        try:
            adapter.load()
        except Exception as error:
            raise AdapterExecutionError("适配器 load 失败") from error

        tile, stride = manifest.tile_size, manifest.tile_size - manifest.overlap
        height = min(tile, source.height)
        probabilities = np.zeros((len(manifest.classes), height, source.width), dtype=np.float64)
        weights = np.zeros((height, source.width), dtype=np.float64)
        validity = np.zeros((height, source.width), dtype=bool)
        accumulator_bytes = probabilities.nbytes + weights.nbytes + validity.nbytes
        # Interior samples of a larger Hann window keep every outer pixel
        # positive, including size-one tiles and non-overlapping tile grids.
        axis = np.hanning(tile + 2)[1:-1]
        hann = axis[:, None] * axis[None, :]
        batches, valid_pixels = 0, 0
        output.parent.mkdir(parents=True, exist_ok=True)
        with NamedTemporaryFile(prefix=f".{output.name}.", suffix=".tmp.tif", dir=output.parent, delete=False) as file:
            temporary = Path(file.name)
        try:
            with rasterio.open(temporary, "w", driver="GTiff", width=source.width, height=source.height,
                               count=1, dtype="uint8", nodata=manifest.output.nodata,
                               crs=source.crs, transform=source.transform, BIGTIFF="IF_SAFER") as destination:
                for y in range(0, source.height, stride):
                    # Schedule one tile-row at a time: no full-image array and
                    # at most batch_size tiles per forward (including tails).
                    for start in range(0, source.width, stride * manifest.batch_size):
                        xs = range(start, min(start + stride * manifest.batch_size, source.width), stride)
                        tiles = [[] for _ in datasets]
                        positions = []
                        for x in xs:
                            read = [_read_tile(dataset, manifest, x, y) for dataset in datasets]
                            valid = np.logical_and.reduce([item[1] for item in read])
                            h, w = valid.shape
                            validity[:h, x:x + w] |= valid
                            if not valid.any():
                                continue
                            for index, (data, _) in enumerate(read):
                                data[:, :h, :w][:, ~valid] = 0
                                tiles[index].append(data)
                            positions.append((x, h, w, valid))
                        if not positions:
                            continue
                        inputs = [np.stack(items) for items in tiles]
                        if batches == 0 and on_inference_started is not None:
                            on_inference_started()
                        try:
                            prediction = adapter.predict(*inputs)
                        except Exception as error:
                            raise AdapterExecutionError("适配器 predict 失败") from error
                        prediction = validate_probabilities(prediction, (len(positions), len(manifest.classes), tile, tile))
                        batches += 1
                        for index, (x, h, w, valid) in enumerate(positions):
                            weight = hann[:h, :w] * valid
                            probabilities[:, :h, x:x + w] += prediction[index, :, :h, :w] * weight
                            weights[:h, x:x + w] += weight
                    rows = min(stride, source.height - y)
                    valid = validity[:rows] & (weights[:rows] > 0)
                    if np.any(validity[:rows] & ~valid):
                        raise AdapterContractError("有效像素未被概率覆盖")
                    if manifest.model_type == "land-cover":
                        labels = np.asarray(manifest.class_mapping, dtype=np.uint8)[probabilities[:, :rows].argmax(axis=0)]
                    else:
                        change = probabilities[manifest.class_mapping.index(1), :rows]
                        labels = (change >= weights[:rows] * manifest.threshold).astype(np.uint8)
                    labels[~valid] = manifest.output.nodata
                    destination.write(labels, 1, window=Window(0, y, source.width, rows))
                    valid_pixels += int(valid.sum())
                    for buffer in (probabilities, weights, validity):
                        buffer[..., :height - rows, :] = buffer[..., rows:, :]
                        buffer[..., height - rows:, :] = 0
            os.replace(temporary, output)
        finally:
            temporary.unlink(missing_ok=True)
    return RunResult(output, valid_pixels, batches, accumulator_bytes)
