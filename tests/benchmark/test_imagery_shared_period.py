from hashlib import file_digest

import numpy as np
import rasterio
from rasterio.transform import from_origin
from rasterio.windows import Window


def test_constructed_2023_changes_pixels_and_preserves_2024_window_grid_and_mask(tmp_path):
    from tests.benchmark.imagery_shared_period import construct_earlier

    original, earlier = tmp_path / '2024.tif', tmp_path / 'constructed-2023.tif'
    values = np.arange(72, dtype=np.uint8).reshape((3, 4, 6))
    values[0, 1, 4] = 124
    mask = np.full((4, 6), 255, dtype=np.uint8)
    mask[1, 2] = 0
    with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=True), rasterio.open(
        original, 'w', driver='GTiff', width=6, height=4, count=3, dtype='uint8', crs='EPSG:4528',
        transform=from_origin(40591000, 3565280, 1, 1),
    ) as dataset:
        dataset.write(values)
        dataset.write_mask(mask)
    with original.open('rb') as stream:
        before_digest = file_digest(stream, 'sha256').hexdigest()

    info = construct_earlier(original, earlier, Window(2, 1, 3, 2))

    assert info['kind'] == 'constructed_from_2024'
    assert info['parent_window'] == [2, 1, 3, 2]
    assert info['changed_band_1_valid_pixels'] == 5
    assert info['valid_pixels'] == 5
    with rasterio.open(earlier) as output:
        assert output.transform == from_origin(40591002, 3565279, 1, 1)
        np.testing.assert_array_equal(output.read_masks(1), mask[1:3, 2:5])
        assert output.read(1).tolist() == [[8, 137, 251], [142, 143, 144]]
        np.testing.assert_array_equal(output.read(2), values[1, 1:3, 2:5])
    with original.open('rb') as stream:
        assert file_digest(stream, 'sha256').hexdigest() == before_digest


def test_stop_capability_distinguishes_missing_route_from_a_future_route():
    from tests.benchmark.imagery_shared_period import stop_capability

    commands = ['POST /api/change-results', 'POST /api/change-results/{request_id}/retry']
    assert stop_capability(commands)['status'] == 'unsupported'

    available = stop_capability(commands + ['POST /api/change-results/{request_id}/stop'])
    assert available['routes'] == ['POST /api/change-results/{request_id}/stop']
    assert available['status'] == 'route_present_requires_acceptance'
    assert available['stop_attempted'] is False
