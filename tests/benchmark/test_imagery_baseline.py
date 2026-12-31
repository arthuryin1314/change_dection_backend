from hashlib import sha256
import json
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

import numpy as np
import pytest
import rasterio
from rasterio.enums import Resampling
from rasterio.transform import from_origin


def raster(path, values, *, resolution=1, rgb=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    height, width = values.shape
    with rasterio.open(path, 'w', driver='GTiff', count=3 if rgb else 1, width=width, height=height,
                       dtype='uint8', nodata=0 if rgb else None, crs='EPSG:6933',
                       transform=from_origin(500_000, 3_200_000, resolution, resolution)) as dataset:
        for band in dataset.indexes:
            dataset.write(values, band)
        if rgb:
            dataset.build_overviews([2], Resampling.nearest)


def run_cli(*args):
    return subprocess.run([sys.executable, '-m', 'tests.benchmark.imagery', *(str(arg) for arg in args)],
                          cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, encoding='utf-8')


def test_inventory_records_read_only_source_grid_overviews_and_effective_mask(tmp_path):
    source = tmp_path / '2024.tif'
    raster(source, np.array([[5, 5, 5, 5], [0, 5, 5, 5], [0, 5, 5, 5], [0, 5, 5, 5]], dtype=np.uint8), rgb=True)
    source_bytes = source.read_bytes()
    output = tmp_path / 'inventory.json'

    run = run_cli('inventory', '--raster', f'2024={source}', '--output', output)

    assert run.returncode == 0, run.stderr
    entry = json.loads(output.read_text(encoding='utf-8'))['rasters']['2024']
    assert entry['file']['bytes'] == len(source_bytes)
    assert entry['file']['sha256'] == sha256(source_bytes).hexdigest()
    assert entry['grid']['crs'] == 'EPSG:6933'
    assert entry['grid']['transform'] == [1, 0, 500_000, 0, -1, 3_200_000]
    assert entry['overview_factors_by_band'] == [[2], [2], [2]]
    assert entry['mask']['valid_pixels'] == 13
    assert entry['mask']['invalid_pixels'] == 3
    assert source.read_bytes() == source_bytes


@pytest.mark.parametrize(('resolution', 'mode', 'valid_pixels'), [(1, 'DIRECT', 15), (2, 'WARPED', 4)])
def test_pair_uses_real_matrix_and_transition_artifacts(tmp_path, resolution, mode, valid_pixels):
    before = tmp_path / 'before'
    after = tmp_path / 'after'
    raster(before / 'classes.tif', np.full((4, 4), 2, dtype=np.uint8))
    before_mask = np.ones((4, 4), dtype=np.uint8)
    before_mask[0, 0] = 0
    raster(before / 'valid_mask.tif', before_mask)
    edge = 4 // resolution
    raster(after / 'classes.tif', np.full((edge, edge), 3, dtype=np.uint8), resolution=resolution)
    raster(after / 'valid_mask.tif', np.ones((edge, edge), dtype=np.uint8), resolution=resolution)
    output, artifacts = tmp_path / 'pair.json', tmp_path / 'artifacts'

    run = run_cli('pair', '--before', before, '--after', after, '--artifacts', artifacts, '--output', output)

    assert run.returncode == 0, run.stderr
    result = json.loads(output.read_text(encoding='utf-8'))
    assert result['matrix']['analysis']['alignment_mode'] == mode
    assert result['matrix']['transition_pixel_counts'][15] == valid_pixels
    assert result['matrix']['matrix_m2'][2][3] == pytest.approx(result['matrix']['common_valid_area_m2'])
    assert result['stages']['matrix']['source_read']['calls'] == 4
    # The coarse source already matches the analysis grid in the warped fixture.
    assert result['stages']['matrix']['alignment']['calls'] == (1 if mode == 'WARPED' else 0)
    assert {path.name for path in (artifacts / '1').iterdir()} == {'transition.tif', 'visualization.png', 'legend.json'}
    with rasterio.open(artifacts / '1' / 'transition.tif') as transition:
        assert np.count_nonzero(transition.read(1) == 15) == valid_pixels
    assert not (tmp_path / '.locks').exists()


def test_exports_package_saved_transition_and_create_vector(tmp_path):
    before, after = tmp_path / 'before', tmp_path / 'after'
    for folder, code in [(before, 2), (after, 3)]:
        raster(folder / 'classes.tif', np.full((4, 4), code, dtype=np.uint8))
        raster(folder / 'valid_mask.tif', np.ones((4, 4), dtype=np.uint8))
    pair, artifacts = tmp_path / 'pair.json', tmp_path / 'artifacts'
    prepared = run_cli('pair', '--before', before, '--after', after, '--artifacts', artifacts, '--output', pair)
    assert prepared.returncode == 0, prepared.stderr
    output, downloads = tmp_path / 'exports.json', tmp_path / 'downloads'

    run = run_cli('exports', '--pair-evidence', pair, '--artifacts', artifacts, '--downloads', downloads,
                  '--zip', '--vector', '--output', output)

    assert run.returncode == 0, run.stderr
    evidence = json.loads(output.read_text(encoding='utf-8'))
    assert evidence['zip']['members'] == ['transition.tif', 'visualization.png', 'legend.json']
    assert evidence['vector']['features'] == 1
    with ZipFile(downloads / 'change-result-1.zip') as archive:
        assert archive.read('transition.tif') == (artifacts / '1' / 'transition.tif').read_bytes()
    assert not list(artifacts.glob('.change-result-*.zip'))


def test_prepare_direct_keeps_after_classes_and_mask_on_reference_grid(tmp_path):
    before, after = tmp_path / 'before', tmp_path / 'after'
    raster(before / 'classes.tif', np.full((4, 4), 4, dtype=np.uint8))
    raster(before / 'valid_mask.tif', np.ones((4, 4), dtype=np.uint8))
    raster(after / 'classes.tif', np.array([[2, 3], [1, 5]], dtype=np.uint8), resolution=2)
    raster(after / 'valid_mask.tif', np.array([[1, 0], [1, 1]], dtype=np.uint8), resolution=2)
    output, result = tmp_path / 'direct.json', tmp_path / 'ready-after'

    run = run_cli('prepare-direct', '--reference', before, '--source', after, '--aligned', result, '--output', output)

    assert run.returncode == 0, run.stderr
    evidence = json.loads(output.read_text(encoding='utf-8'))
    assert evidence['resampling'] == 'nearest_target_pixel_center'
    assert evidence['valid_pixels'] == 12
    with rasterio.open(result / 'classes.tif') as dataset, rasterio.open(result / 'valid_mask.tif') as mask:
        assert dataset.transform == mask.transform == from_origin(500_000, 3_200_000, 1, 1)
        assert dataset.read(1).tolist() == [[2, 2, 0, 0], [2, 2, 0, 0], [1, 1, 5, 5], [1, 1, 5, 5]]
        assert mask.read(1).tolist() == [[1, 1, 0, 0], [1, 1, 0, 0], [1, 1, 1, 1], [1, 1, 1, 1]]
