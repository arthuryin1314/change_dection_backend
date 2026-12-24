import numpy as np
import pytest
import rasterio
from rasterio.transform import from_origin
from pydantic import ValidationError

from schemas.model.manifest import ModelManifest
from tests.support.model_package_fixtures import change_manifest, valid_manifest
from tests.support.rasters import write_raster

from rs_runner import AdapterContractError, validate_probabilities


def test_probability_contract_preserves_batch_and_rejects_labels():
    probabilities = np.array([[[[0.2]], [[0.8]]]], dtype=np.float32)
    assert validate_probabilities(probabilities, (1, 2, 1, 1)) is probabilities
    with pytest.raises(AdapterContractError, match="形状"):
        validate_probabilities(np.ones((1, 1, 1), dtype=np.uint8), (1, 2, 1, 1))


@pytest.mark.parametrize("value", [
    np.zeros((2, 2, 1, 1), dtype=np.float32),
    np.zeros((1, 3, 1, 1), dtype=np.float32),
    np.array([[[[0]], [[1]]]], dtype=np.uint8),
    np.array([[[[np.nan]], [[1.0]]]]),
    np.array([[[[np.inf]], [[0.0]]]]),
    np.array([[[[-0.1]], [[1.1]]]]),
    np.array([[[[0.2]], [[0.3]]]]),
])
def test_invalid_probability_batches_are_rejected(value):
    with pytest.raises(AdapterContractError):
        validate_probabilities(value, (1, 2, 1, 1))


def test_sigmoid_and_reversed_softmax_convert_to_no_change_change():
    from rs_runner import change_probabilities

    sigmoid = np.array([[[[0.25, 0.75]]]], dtype=np.float32)
    expected = np.array([[[[0.75, 0.25]], [[0.25, 0.75]]]], dtype=np.float32)
    np.testing.assert_array_equal(change_probabilities(sigmoid, change_channel=0), expected)
    softmax = np.array([[[[0.25, 0.75]], [[0.75, 0.25]]]], dtype=np.float32)
    np.testing.assert_array_equal(change_probabilities(softmax, change_channel=0), expected)
    np.testing.assert_array_equal(change_probabilities(expected, change_channel=1), expected)


def test_change_manifest_requires_explicit_threshold_and_binary_semantics():
    assert ModelManifest.model_validate(change_manifest(threshold=0.7)).threshold == 0.7
    for overrides in ({"threshold": None}, {"threshold": 1.1},
                      {"classes": [{"id": 0, "name": "变化"}, {"id": 1, "name": "未变化"}]},
                      {"class_mapping": [0, 0]}):
        with pytest.raises(ValidationError):
            ModelManifest.model_validate(change_manifest(**overrides))
    with pytest.raises(ValidationError):
        ModelManifest.model_validate(valid_manifest(model_type="change-detection", inputs=2))


class ConstantAdapter:
    def __init__(self, classes=6, channel=0):
        self.classes = classes
        self.channel = channel
        self.loads = 0
        self.batches = []

    def load(self):
        self.loads += 1

    def predict(self, *batches):
        self.batches.append(tuple(batch.copy() for batch in batches))
        batch = batches[0]
        result = np.zeros((len(batch), self.classes, *batch.shape[2:]), dtype=np.float32)
        result[:, self.channel] = 1
        return result


def small_manifest(**overrides):
    return ModelManifest.model_validate(valid_manifest(
        tile_size=4, overlap=2, size_divisor=2, batch_size=2, **overrides))


def test_runner_reports_inference_once_when_a_batch_enters_prediction(tmp_path):
    from rs_runner import run

    events = []

    class ObservedAdapter(ConstantAdapter):
        def load(self):
            events.append("load")

        def predict(self, batch):
            events.append("predict")
            return super().predict(batch)

    source = write_raster(tmp_path / "input.tif", np.ones((3, 5, 5), dtype=np.uint8))
    run(small_manifest(), [source], tmp_path / "output.tif", ObservedAdapter(),
        on_inference_started=lambda: events.append("start"))

    assert events[:3] == ["load", "start", "predict"]
    assert len(events) > 3
    assert set(events[3:]) == {"predict"}


def test_single_input_preserves_grid_maps_classes_and_keeps_valid_black_background(tmp_path):
    from rs_runner import run

    data = np.zeros((3, 3, 5), dtype=np.uint8)
    data[:, 1, 2] = 255
    source = write_raster(tmp_path / "input.tif", data)
    output = tmp_path / "output.tif"
    adapter = ConstantAdapter(channel=5)
    result = run(small_manifest(class_mapping=[5, 4, 3, 2, 1, 0]), [source], output, adapter)
    with rasterio.open(output) as dataset, rasterio.open(source) as original:
        assert (dataset.crs, dataset.transform, dataset.shape) == (original.crs, original.transform, original.shape)
        expected = np.zeros((3, 5), dtype=np.uint8)
        expected[1, 2] = 255
        np.testing.assert_array_equal(dataset.read(1), expected)
        assert np.count_nonzero(dataset.read_masks(1)) == 14
        assert dataset.nodata == 255
    assert result.valid_pixels == 14
    assert adapter.loads == 1
    assert all(batch[0].shape[2:] == (4, 4) for batch in adapter.batches)


def test_hann_fuses_probabilities_before_argmax_including_overlap_edges(tmp_path):
    from rs_runner import run

    class ContextAdapter(ConstantAdapter):
        def predict(self, batch):
            result = np.zeros((len(batch), 6, 4, 4), dtype=np.float32)
            for index, data in enumerate(batch):
                # Independent worked example: middle tile votes 95% class 1;
                # other tiles vote 40%. Hann ratio at shared pixels is 2.618:1.
                p = 0.95 if data[0, 0, 0] == 2 else 0.4
                result[index, 0] = 1 - p
                result[index, 1] = p
            return result

    data = np.tile(np.arange(6, dtype=np.uint8), (3, 1, 1))
    source = write_raster(tmp_path / "input.tif", data)
    output = tmp_path / "output.tif"
    manifest = small_manifest(normalization={"scale": 1.0, "offset": 0.0})
    run(manifest, [source], output, ContextAdapter())
    with rasterio.open(output) as dataset:
        np.testing.assert_array_equal(dataset.read(1), [[0, 0, 1, 1, 1, 1]])


@pytest.mark.parametrize("size,overlap", [(1, 0), (4, 0), (5, 2), (9, 3)])
def test_hann_has_positive_coverage_at_all_image_and_tile_edges(tmp_path, size, overlap):
    from rs_runner import run

    source = write_raster(tmp_path / "input.tif", np.zeros((3, size, size), dtype=np.uint8))
    output = tmp_path / "output.tif"
    manifest = small_manifest().model_copy(update={"overlap": overlap})
    if size == 1:
        manifest = ModelManifest.model_validate(valid_manifest(
            tile_size=1, overlap=0, size_divisor=1, batch_size=1))
    run(manifest, [source], output, ConstantAdapter(channel=3))
    with rasterio.open(output) as dataset:
        assert np.all(dataset.read(1) == 3)
        assert np.all(dataset.read_masks(1) == 255)


def test_bands_normalization_padding_and_partial_batches_are_explicit(tmp_path):
    from rs_runner import run

    data = np.stack([np.full((3, 5), value, dtype=np.uint16) for value in (10, 30, 50)])
    data[2, 1, 1] = 255
    source = write_raster(tmp_path / "input.tif", data)
    adapter = ConstantAdapter()
    manifest = small_manifest(input_bands=[3, 1], input_dtype="uint16",
                              normalization={"scale": 0.5, "offset": -1.0})
    run(manifest, [source], tmp_path / "output.tif", adapter)
    assert [len(items[0]) for items in adapter.batches] == [2, 1, 2, 1]
    first = adapter.batches[0][0]
    assert first.dtype == np.float32
    assert first.shape == (2, 2, 4, 4)
    assert first[0, 0, 0, 0] == 24
    assert first[0, 1, 0, 0] == 4
    assert np.all(first[0, :, 1, 1] == 0)  # Invalid in one selected band.
    assert np.all(first[0, :, 3] == 0)  # Edge padding after normalization.
    assert np.all(first[1, :, :, 3] == 0)


def test_two_inputs_share_tiles_and_use_intersection_mask_and_manifest_threshold(tmp_path):
    from rs_runner import change_probabilities, run

    class DifferenceAdapter(ConstantAdapter):
        def predict(self, first, second):
            self.batches.append((first.copy(), second.copy()))
            probability = np.where(second[:, :1] > first[:, :1], 0.6, 0.2).astype(np.float32)
            return change_probabilities(probability, change_channel=0)

    first = np.zeros((3, 3, 5), dtype=np.uint8)
    second = np.ones_like(first)
    first[:, 0, 0] = 255
    second[:, 2, 4] = 255
    paths = [write_raster(tmp_path / "first.tif", first), write_raster(tmp_path / "second.tif", second)]
    manifest = ModelManifest.model_validate(change_manifest(
        tile_size=4, overlap=2, size_divisor=2, batch_size=2, threshold=0.7))
    adapter = DifferenceAdapter(classes=2)
    output = tmp_path / "output.tif"
    result = run(manifest, paths, output, adapter)
    with rasterio.open(output) as dataset:
        expected = np.zeros((3, 5), dtype=np.uint8)
        expected[0, 0] = expected[2, 4] = 255
        np.testing.assert_array_equal(dataset.read(1), expected)
    assert result.valid_pixels == 13
    assert adapter.loads == 1
    assert all(a.shape == b.shape for a, b in adapter.batches)
    assert np.all(adapter.batches[0][0][0, :, 0, 0] == 0)
    assert np.all(adapter.batches[0][1][0, :, 0, 0] == 0)


@pytest.mark.parametrize(("second_shape", "overrides"), [
    pytest.param((3, 5), {"crs": "EPSG:3857"}, id="crs"),
    pytest.param((3, 5), {"transform": from_origin(500001, 3200000, 0.8, 0.8)}, id="origin"),
    pytest.param((3, 5), {"transform": from_origin(500000, 3200000, 1.0, 1.0)}, id="resolution"),
    pytest.param((3, 6), {}, id="width"),
    pytest.param((4, 5), {}, id="height"),
])
def test_mismatched_pair_is_rejected_before_loading_or_output(tmp_path, second_shape, overrides):
    from rs_runner import RunnerInputError, run

    first = write_raster(tmp_path / "first.tif", np.zeros((3, 3, 5), dtype=np.uint8))
    second = write_raster(tmp_path / "second.tif", np.zeros((3, *second_shape), dtype=np.uint8), **overrides)
    adapter = ConstantAdapter(classes=2)
    with pytest.raises(RunnerInputError, match="网格必须一致，不自动重采样"):
        run(ModelManifest.model_validate(change_manifest()), [first, second], tmp_path / "output.tif", adapter)
    assert adapter.loads == 0
    assert not (tmp_path / "output.tif").exists()


@pytest.mark.parametrize("stage", ["load", "predict", "contract"])
@pytest.mark.parametrize("existing", [False, True])
def test_adapter_failures_leave_no_partial_output_and_preserve_previous_result(tmp_path, stage, existing):
    from rs_runner import AdapterExecutionError, run

    class BrokenAdapter(ConstantAdapter):
        def load(self):
            if stage == "load":
                raise RuntimeError("weight missing")

        def predict(self, batch):
            if stage == "predict":
                raise RuntimeError("forward failed")
            return np.zeros((len(batch), 6, 4, 4), dtype=np.float32)

    source = write_raster(tmp_path / "input.tif", np.zeros((3, 5, 5), dtype=np.uint8))
    output = tmp_path / "output.tif"
    if existing:
        output.write_bytes(b"previous-success")
    with pytest.raises((AdapterExecutionError, AdapterContractError)):
        run(small_manifest(), [source], output, BrokenAdapter())
    assert output.read_bytes() == b"previous-success" if existing else not output.exists()
    assert sorted(path.name for path in tmp_path.iterdir()) == (["input.tif", "output.tif"] if existing else ["input.tif"])


def test_strip_accumulator_has_height_independent_memory_bound(tmp_path):
    from rs_runner import run

    results = []
    for height in (4, 101):
        source = write_raster(tmp_path / f"input-{height}.tif", np.zeros((3, height, 7), dtype=np.uint8))
        result = run(small_manifest(), [source], tmp_path / f"output-{height}.tif", ConstantAdapter())
        results.append(result)
        assert result.valid_pixels == height * 7
    # Six float64 probability channels + float64 weights + one boolean mask.
    assert results[0].accumulator_bytes == results[1].accumulator_bytes == 1596


def test_failure_after_a_written_strip_preserves_previous_output(tmp_path):
    from rs_runner import AdapterExecutionError, run

    class LateFailure(ConstantAdapter):
        def predict(self, batch):
            if self.batches:
                raise RuntimeError("failure after first strip")
            return super().predict(batch)

    source = write_raster(tmp_path / "input.tif", np.zeros((3, 9, 1), dtype=np.uint8))
    output = tmp_path / "output.tif"
    output.write_bytes(b"previous-success")
    with pytest.raises(AdapterExecutionError) as error:
        run(small_manifest(), [source], output, LateFailure())
    assert str(error.value.__cause__) == "failure after first strip"
    assert output.read_bytes() == b"previous-success"
    assert not list(tmp_path.glob(".*.tmp.tif"))


def test_atomic_publish_failure_cleans_temporary_output(tmp_path, monkeypatch):
    import os
    from rs_runner import run

    source = write_raster(tmp_path / "input.tif", np.zeros((3, 3, 5), dtype=np.uint8))
    output = tmp_path / "output.tif"
    output.write_bytes(b"previous-success")

    def unavailable(*args):
        raise PermissionError("destination locked")

    monkeypatch.setattr(os, "replace", unavailable)
    with pytest.raises(PermissionError, match="destination locked"):
        run(small_manifest(), [source], output, ConstantAdapter())
    assert output.read_bytes() == b"previous-success"
    assert not list(tmp_path.glob(".*.tmp.tif"))


def test_input_alias_and_missing_bands_are_rejected(tmp_path):
    from rs_runner import RunnerInputError, run

    source = write_raster(tmp_path / "input.tif", np.zeros((3, 3, 5), dtype=np.uint8))
    original = source.read_bytes()
    with pytest.raises(RunnerInputError, match="覆盖输入"):
        run(small_manifest(), [source], source, ConstantAdapter())
    assert source.read_bytes() == original
    with pytest.raises(RunnerInputError, match="波段"):
        run(small_manifest(input_bands=[4]), [source], tmp_path / "output.tif", ConstantAdapter())
    with pytest.raises(RunnerInputError, match="模型要求的 1 幅不符"):
        run(small_manifest(), [], tmp_path / "output.tif", ConstantAdapter())


def test_all_invalid_skips_forward_and_writes_independent_nodata(tmp_path):
    from rs_runner import run

    source = write_raster(tmp_path / "input.tif", np.full((3, 3, 5), 255, dtype=np.uint8))
    adapter = ConstantAdapter()
    result = run(small_manifest(), [source], tmp_path / "output.tif", adapter)
    assert result.valid_pixels == 0
    assert result.batches == 0
    assert adapter.loads == 1
    assert not adapter.batches
    with rasterio.open(result.output_path) as dataset:
        assert np.all(dataset.read(1) == 255)
        assert not dataset.read_masks(1).any()


def test_masked_nan_is_ignored_but_unmasked_nonfinite_is_rejected(tmp_path):
    from rs_runner import RunnerInputError, run

    data = np.zeros((3, 3, 5), dtype=np.float32)
    data[:, 1, 2] = np.nan
    masked = write_raster(tmp_path / "masked.tif", data, nodata=np.nan)
    result = run(small_manifest(), [masked], tmp_path / "masked-output.tif", ConstantAdapter())
    assert result.valid_pixels == 14
    unmasked = write_raster(tmp_path / "unmasked.tif", data, nodata=None)
    with pytest.raises(RunnerInputError, match="NaN/Inf"):
        run(small_manifest(), [unmasked], tmp_path / "output.tif", ConstantAdapter())


def test_integer_dtype_does_not_silently_wrap_valid_source_values(tmp_path):
    from rs_runner import RunnerInputError, run

    source = write_raster(tmp_path / "input.tif", np.full((3, 1, 1), 256, dtype=np.uint16), nodata=None)
    with pytest.raises(RunnerInputError, match="input_dtype"):
        run(small_manifest(input_dtype="uint8"), [source], tmp_path / "output.tif", ConstantAdapter())


def test_numpy_peak_memory_does_not_grow_with_raster_height(tmp_path):
    import gc
    import tracemalloc
    from rs_runner import run

    class StatelessAdapter:
        def load(self):
            pass

        def predict(self, batch):
            result = np.zeros((len(batch), 6, *batch.shape[2:]), dtype=np.float32)
            result[:, 0] = 1
            return result

    manifest = ModelManifest.model_validate(valid_manifest(
        tile_size=16, overlap=4, size_divisor=4, batch_size=2))
    peaks = []
    for height in (32, 4096):
        source = write_raster(tmp_path / f"input-{height}.tif", np.zeros((3, height, 32), dtype=np.uint8))
        gc.collect()
        tracemalloc.start()
        try:
            run(manifest, [source], tmp_path / f"output-{height}.tif", StatelessAdapter())
            peaks.append(tracemalloc.get_traced_memory()[1])
        finally:
            tracemalloc.stop()
    # A full six-channel float64 accumulator for the tall input alone needs
    # 6 MiB; Python/NumPy tracked peaks stay within a 512 KiB envelope instead.
    # GDAL native cache and a real model's memory are outside tracemalloc.
    assert peaks[1] < peaks[0] + 512 * 1024


@pytest.mark.parametrize("value,channel", [
    (np.zeros((1, 3, 1, 1), dtype=np.float32), 0),
    (np.zeros((1, 2, 1, 1), dtype=np.float32), 0),
    (np.ones((1, 1, 1, 1), dtype=np.uint8), 0),
    (np.full((1, 1, 1, 1), 1.1, dtype=np.float32), 0),
    (np.full((1, 1, 1, 1), 0.5, dtype=np.float32), 1),
])
def test_change_probability_conversion_rejects_invalid_activations(value, channel):
    from rs_runner import change_probabilities

    with pytest.raises(AdapterContractError):
        change_probabilities(value, change_channel=channel)
