"""Replay the #96 frozen spatial baselines with their original input files."""

import argparse
import hashlib
import json
import platform
from contextlib import ExitStack
from dataclasses import asdict
from pathlib import Path, PureWindowsPath
from shutil import copyfile
from tempfile import TemporaryDirectory

import numpy as np
import pyproj
import rasterio
from rasterio.warp import reproject
from rasterio.windows import Window

from services.change.artifacts import write_change_artifacts
from services.change.transition_matrix import compute_transition_matrix_m2
from services.change.transition_raster import TransitionRaster, open_classification_sources
from utils.gis.classification_area import summarize_classification_area_m2


REPO = Path(__file__).resolve().parents[2]
FROZEN = REPO / 'evidence/ticket-96-transition/frozen'
INPUT_KEYS = tuple(f'{period}_{kind}_path' for period in ('before', 'after') for kind in ('classes', 'valid_mask'))
NAMES = ('A53-B53', 'direct', 'warped')


def load(path):
    return json.loads(path.read_text(encoding='utf-8'))


def sha256(path):
    with path.open('rb') as stream:
        return hashlib.file_digest(stream, 'sha256').hexdigest()


def grid(dataset):
    return [dataset.width, dataset.height, str(dataset.crs), list(dataset.transform[:6])]


def verify_file(path, frozen):
    assert path.is_file(), f'Missing original baseline GeoTIFF: {path}'
    assert path.stat().st_size == frozen['size'], f'Wrong baseline file size: {path}'
    assert sha256(path) == frozen['sha256'], f'Wrong baseline file digest: {path}'
    with rasterio.open(path) as dataset:
        assert grid(dataset) == frozen['grid'], f'Wrong baseline grid: {path}'


def retained_pair(name, retained, platform_evidence):
    if name == 'A53-B53':
        comparison = platform_evidence['comparisons'][0]
        paths = {}
        for key in INPUT_KEYS:
            period, kind = key.split('_', 1)
            result_id = comparison[f'{period}_result_id']
            paths[key] = retained / 'v01-53' / f'{result_id}-{kind}.tif'
        return paths, retained / 'v01-53/matrix.tif'

    def local_path(record):
        parts = PureWindowsPath(record['path']).parts
        return retained.joinpath(*parts[parts.index('.tmp') + 1:])

    evidence = load(REPO / f'evidence/ticket-59/{name}-pair.json')
    paths = {key: local_path(evidence['inputs'][key]) for key in INPUT_KEYS}
    return paths, local_path(evidence['artifacts']['transition.tif'])


def projected_cell_areas(crs, transform, width, height):
    # The frozen EPSG:4528 baseline uses projection scale at the middle row.
    crs = pyproj.CRS(crs)
    x = transform.c + (np.arange(width) + 0.5) * transform.a
    y = np.full(width, transform.f + height / 2 * transform.e)
    longitude, latitude = pyproj.Proj(crs)(x, y, inverse=True)
    return abs(transform.a * transform.e) / pyproj.Proj(crs).get_factors(longitude, latitude).areal_scale


def sample_a53(datasets):
    before, valid_before, after, valid_after = (dataset.read(1) for dataset in datasets)
    # Source coordinates in decimetres. At a tie, A53/B53 takes the right
    # column and the upper row. These offsets are specific to this fixture.
    columns = (10 * np.arange(14, 512) + 5 - 147) // 8
    rows = (10 * np.arange(512) + 8 - 1) // 8
    inside = (0 <= columns) & (columns < after.shape[1])
    samples = np.ix_(rows, columns.clip(0, after.shape[1] - 1))
    return before[:, 14:], valid_before[:, 14:], after[samples], valid_after[samples] * inside


def verify_a53_ties(datasets, published, aligned):
    before, _, after, after_mask = datasets

    def warp(dataset):
        target = np.full(before.shape, 255, dtype=np.uint8)
        reproject(dataset.read(1), target, src_transform=dataset.transform, src_crs=dataset.crs,
                  dst_transform=before.transform, dst_crs=before.crs, dst_nodata=255)
        return target[:, 14:]

    a, av, b, bv = aligned
    gdal_after, gdal_mask = warp(after), warp(after_mask)
    common = (av == 1) & (bv == 1)
    np.testing.assert_array_equal((av == 1) & (gdal_mask == 1), common)
    gdal_changed = common & (a != gdal_after)
    gdal_codes = np.where(gdal_changed, a * 6 + gdal_after, 255)
    source_codes = published.read(1)
    rows, columns = np.nonzero(source_codes != gdal_codes)
    ties = load(FROZEN / 'gdal-ties.json')
    assert len(rows) == ties['count'] == 961
    assert np.all((columns + 14) % 4 == 3)
    np.testing.assert_array_equal(np.column_stack((rows, columns)), ties['locations'])
    pairs, counts = np.unique(np.column_stack((source_codes[rows, columns], gdal_codes[rows, columns])),
                              axis=0, return_counts=True)
    return {
        'coordinates': 'Zero-based [row, column] in the cropped transition raster',
        'difference_count': int(len(rows)),
        'exact_frozen_locations': True,
        'same_common_mask': True,
        'platform_changed_pixels': int((common & (a != b)).sum()),
        'gdal_changed_pixels': int(gdal_changed.sum()),
        'different_code_pairs': [[int(platform_code), int(gdal_code), int(count)]
                                 for (platform_code, gdal_code), count in zip(pairs, counts, strict=True)],
    }


def verify_single(paths, originals, platform_evidence):
    singles = []
    for period, filename in (('before', 'A53.tif'), ('after', 'B53.tif')):
        classes_path, mask_path = (paths[f'{period}_{kind}_path'] for kind in ('classes', 'valid_mask'))
        comparison = platform_evidence['comparisons'][0]
        single = next(entry for entry in platform_evidence['single'] if entry['id'] == comparison[f'{period}_result_id'])
        with rasterio.open(originals[filename]) as original, rasterio.open(classes_path) as classes_ds, rasterio.open(mask_path) as mask_ds:
            assert grid(original) == grid(classes_ds) == grid(mask_ds)
            valid = np.all(original.read() != 0, axis=0)
            classes = classes_ds.read(1)
            np.testing.assert_array_equal(mask_ds.read(1), valid)
            assert np.all(classes[valid] < 6) and np.all(classes[~valid] == 255)
        areas = summarize_classification_area_m2(classes_path, mask_path)
        np.testing.assert_allclose(areas, single['class_area_m2'], rtol=1e-12, atol=1e-6)
        singles.append({'image': filename, 'grid': grid_from_path(classes_path), 'valid_pixels': int(valid.sum()),
                        'class_counts': np.bincount(classes[valid], minlength=6).tolist(), 'class_area_m2': areas})
    return singles


def grid_from_path(path):
    with rasterio.open(path) as dataset:
        return grid(dataset)


def verify_pixels(name, paths, direct_paths, expected_path, result, published_path, frozen, tolerance):
    width, height = result.grid.width, result.grid.height
    column_counts = np.zeros((37, width), dtype=np.int64)
    pixel_digest, common_digest = hashlib.sha256(), hashlib.sha256()
    ties = None
    with ExitStack() as stack:
        datasets = stack.enter_context(open_classification_sources(tuple(paths.values())))
        actual = TransitionRaster(datasets, result.grid, result.before_window, result.after_window)
        published = stack.enter_context(rasterio.open(published_path))
        expected = stack.enter_context(rasterio.open(expected_path))
        assert grid(published) == grid(expected) == frozen['reference']['grid']
        assert published.count == expected.count == 1
        assert published.dtypes == expected.dtypes == ('uint8',)
        assert published.nodata == expected.nodata == 255
        if name == 'A53-B53':
            aligned = sample_a53(datasets)
            ties = verify_a53_ties(datasets, published, aligned)
        else:
            # #96's original same-grid inputs are the frozen aligned reference
            # for both A2 paths. Read those files directly rather than warping
            # with the production implementation to construct expected pixels.
            reference = [stack.enter_context(rasterio.open(path)) for path in direct_paths.values()]
        for row in range(0, height, 128):
            window = Window(0, row, width, min(128, height - row))
            if name == 'A53-B53':
                a, av, b, bv = [image[row:row + 128] for image in aligned]
            else:
                a, av, b, bv = [dataset.read(1, window=window) for dataset in reference]
            common = (av == 1) & (bv == 1)
            aligned_a, aligned_av = actual.before.read(window)
            aligned_b, aligned_bv = actual.after.read(window)
            detail = f'{name}, rows {row}–{row + int(window.height) - 1}'
            np.testing.assert_array_equal((aligned_av == 1) & (aligned_bv == 1), common, err_msg=detail)
            np.testing.assert_array_equal(aligned_a[common], a[common], err_msg=detail)
            np.testing.assert_array_equal(aligned_b[common], b[common], err_msg=detail)

            codes = np.where(common, a * 6 + b, 36)
            decoded = np.where(common & (a != b), codes, 255)
            raster = published.read(1, window=window)
            np.testing.assert_array_equal(raster, decoded, err_msg=detail)
            np.testing.assert_array_equal(raster, expected.read(1, window=window), err_msg=detail)
            pixel_digest.update(raster)
            common_digest.update(common)
            bins = codes.astype(np.intp) * width + np.arange(width)
            column_counts += np.bincount(bins.ravel(), minlength=37 * width).reshape(37, width)

    counts = column_counts[:36].sum(axis=1).reshape(6, 6)
    np.testing.assert_array_equal(counts, frozen['counts'])
    np.testing.assert_array_equal(counts.sum(axis=1), frozen['rows'])
    np.testing.assert_array_equal(counts.sum(axis=0), frozen['columns'])
    assert result.unchanged_pixel_count == counts.trace()
    assert result.nodata_pixel_count == width * height - counts.sum()
    directed = counts.copy()
    np.fill_diagonal(directed, 0)
    np.testing.assert_array_equal(directed.ravel(), result.transition_pixel_counts)

    weights = projected_cell_areas(result.grid.crs, result.grid.transform, width, height)
    areas = (column_counts[:36] * weights).sum(axis=1).reshape(6, 6)
    np.testing.assert_allclose(areas, result.matrix_m2, **tolerance)
    np.testing.assert_allclose(areas.sum(), result.common_valid_area_m2, **tolerance)
    np.testing.assert_allclose(areas.trace(), result.unchanged_area_m2, **tolerance)
    np.testing.assert_allclose((column_counts[36] * weights).sum(), result.nodata_area_m2, **tolerance)
    return {
        'counts': counts.tolist(), 'rows': counts.sum(axis=1).tolist(), 'columns': counts.sum(axis=0).tolist(),
        'common_valid_pixels': int(counts.sum()), 'changed_pixels': int(directed.sum()),
        'unchanged_pixels': int(counts.trace()), 'nodata_pixels': result.nodata_pixel_count,
        'common_mask_sha256': common_digest.hexdigest(), 'transition_pixels_sha256': pixel_digest.hexdigest(),
        'common_mask_differences': 0, 'before_after_class_differences_inside_common_mask': 0,
        'transition_raster_differences': 0,
        'independent_matrix_max_error_m2': float(np.max(np.abs(areas - result.matrix_m2))),
    }, ties


def verify_pair(name, retained, platform_evidence, originals, direct_paths, scratch, tolerance):
    frozen = load(FROZEN / f'{name}-baseline.json')
    paths, expected_path = retained_pair(name, retained, platform_evidence)
    for path, fixture in zip(paths.values(), frozen['sources'], strict=True):
        verify_file(path, fixture)
    verify_file(expected_path, frozen['reference'])

    # The service takes read locks next to its classification files. Give it
    # isolated copies so even those lock files stay out of the historical data.
    with TemporaryDirectory(prefix=f'{name}-', dir=scratch) as directory:
        destination = Path(directory)
        copies = {}
        for key, path in paths.items():
            period, kind = key.removesuffix('_path').split('_', 1)
            copy = destination / period / f'{kind}.tif'
            copy.parent.mkdir(exist_ok=True)
            copyfile(path, copy)
            copies[key] = copy

        result = compute_transition_matrix_m2(**copies)
        matrix = asdict(result)
        matrix['grid']['crs'] = str(result.grid.crs)
        matrix['grid']['transform'] = list(result.grid.transform[:6])
        deltas = {}
        for key, expected in frozen['matrix'].items():
            if key.endswith('_m2'):
                np.testing.assert_allclose(matrix[key], expected, **tolerance, err_msg=f'{name}: {key}')
                deltas[key] = float(np.max(np.abs(np.asarray(matrix[key]) - expected)))
            else:
                assert matrix[key] == expected, f'{name}: {key}'
        row_areas = np.sum(result.matrix_m2, axis=1)
        column_areas = np.sum(result.matrix_m2, axis=0)
        for key, marginal in (('area_rows', row_areas), ('area_columns', column_areas)):
            np.testing.assert_allclose(marginal, frozen[key], **tolerance)
            deltas[key] = float(np.max(np.abs(marginal - frozen[key])))

        write_change_artifacts(**copies, result=result, storage_root=destination, result_id=1)
        published = destination / '1'
        evidence, ties = verify_pixels(name, copies, direct_paths, expected_path, result,
                                       published / 'transition.tif', frozen, tolerance)
        artifact_digests = {path.name: sha256(path) for path in sorted(published.iterdir())}
        assert artifact_digests == frozen['artifacts'], f'{name}: published artifact bytes differ'
        evidence.update(matrix=matrix, area_rows=row_areas.tolist(), area_columns=column_areas.tolist(),
                        max_abs_delta_from_frozen_m2=deltas, artifacts=artifact_digests,
                        sources=frozen['sources'], originals=frozen['originals'])
        if name == 'A53-B53':
            evidence['gdal_default_nearest'] = ties
            evidence['single_periods'] = verify_single(copies, originals, platform_evidence)
            np.testing.assert_allclose(matrix['matrix_m2'], platform_evidence['comparisons'][0]['matrix_m2'], **tolerance)
        return evidence


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--retained', type=Path, default=REPO / '.tmp')
    parser.add_argument('--original-images', type=Path, required=True, help='Directory containing the two A2 *_cut.tif files')
    parser.add_argument('--scratch', type=Path, required=True)
    parser.add_argument('--output', type=Path, required=True)
    parser.add_argument('--case', choices=NAMES, action='append')
    args = parser.parse_args()
    args.scratch.mkdir(parents=True, exist_ok=True)

    environment = load(FROZEN / 'baseline-environment.json')
    actual = {'python': platform.python_version(), 'numpy': np.__version__, 'rasterio': rasterio.__version__,
              'gdal': rasterio.__gdal_version__, 'pyproj': pyproj.__version__, 'proj': pyproj.proj_version_str}
    assert actual['gdal'] == environment['gdal'], (actual['gdal'], environment['gdal'])
    tolerance = {'atol': environment['area_m2_atol'], 'rtol': environment['area_m2_rtol']}
    platform_evidence = load(args.retained / 'v01-53/evidence.json')
    direct_paths, _ = retained_pair('direct', args.retained, platform_evidence)
    cases = args.case or NAMES
    if any(name != 'A53-B53' for name in cases):
        for path, fixture in zip(direct_paths.values(), load(FROZEN / 'direct-baseline.json')['sources'], strict=True):
            verify_file(path, fixture)

    checked_originals = set()
    evidence = {'environment': actual, 'frozen_base': environment['base'], 'area_m2_tolerance': tolerance, 'cases': {}}
    for name in cases:
        frozen = load(FROZEN / f'{name}-baseline.json')
        folder = args.retained / 'v01-53' if name == 'A53-B53' else args.original_images
        originals = {filename: folder / filename for filename in frozen['originals']}
        for filename, path in originals.items():
            if path not in checked_originals:
                verify_file(path, frozen['originals'][filename])
                checked_originals.add(path)
        print(f'Checking {name}', flush=True)
        evidence['cases'][name] = verify_pair(name, args.retained, platform_evidence, originals, direct_paths,
                                              args.scratch, tolerance)
        counts = evidence['cases'][name]
        print(f'{name}: {counts["common_valid_pixels"]:,} common pixels, {counts["changed_pixels"]:,} changes', flush=True)
    args.output.parent.mkdir(parents=True, exist_ok=True)
    args.output.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    main()
