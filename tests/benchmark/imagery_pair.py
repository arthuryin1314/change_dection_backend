"""Time the frozen matrix and transition map pipeline on disposable copies."""

from contextlib import contextmanager, ExitStack
from dataclasses import asdict
from functools import wraps
from pathlib import Path
from shutil import copy2
from tempfile import TemporaryDirectory
from time import perf_counter, time_ns
from unittest.mock import patch

import rasterio
from rasterio.windows import Window

from services.change import artifacts, transition_matrix, transition_raster
from utils.gis.classification_storage import AtomicClassificationWriter, RasterGrid
from utils.gis.gdal_cache import bounded_gdal_cache, GDAL_CACHE_BYTES


class StageTimes:
    def __init__(self, *names):
        self.samples = {name: {'calls': 0, 'seconds': 0.0} for name in names}

    @contextmanager
    def measure(self, name, *, exclude=None):
        nested = self.samples[exclude]['seconds'] if exclude is not None else 0.0
        started = perf_counter()
        try:
            yield
        finally:
            sample = self.samples[name]
            sample['calls'] += 1
            elapsed = perf_counter() - started
            if exclude is not None:
                elapsed -= self.samples[exclude]['seconds'] - nested
            sample['seconds'] += elapsed

    def wrap(self, function, name, *, exclude=None):
        @wraps(function)
        def measured(*args, **kwargs):
            with self.measure(name, exclude=exclude):
                return function(*args, **kwargs)

        return measured


class ObservedDataset:
    def __init__(self, dataset, times, *, source=False):
        self.dataset = dataset
        if source:
            self.read = times.wrap(dataset.read, 'source_read')
        elif hasattr(dataset, 'write'):
            self.write = times.wrap(dataset.write, 'raster_write')

    def __getattr__(self, name):
        return getattr(self.dataset, name)


class ObservedRasterio:
    def __init__(self, paths, times):
        self.paths = set(paths)
        self.times = times

    @contextmanager
    def open(self, path, *args, **kwargs):
        if path in self.paths:
            with ExitStack() as stack:
                with self.times.measure('source_open'):
                    dataset = stack.enter_context(rasterio.open(path, *args, **kwargs))
                yield ObservedDataset(dataset, self.times, source=True)
            return
        with ExitStack() as stack:
            dataset = stack.enter_context(rasterio.open(path, *args, **kwargs))
            if 'raster_write' in self.times.samples and hasattr(dataset, 'write'):
                yield ObservedDataset(dataset, self.times)
                with self.times.measure('raster_write'):
                    stack.close()
            else:
                yield dataset

    def __getattr__(self, name):
        return getattr(rasterio, name)


@contextmanager
def observe(module, paths, stages):
    original_lock = transition_raster.classification_raster_read_lock

    @contextmanager
    def lock(*args, **kwargs):
        with ExitStack() as stack:
            with stages.measure('lock_acquire'):
                stack.enter_context(original_lock(*args, **kwargs))
            yield

    with ExitStack() as stack:
        observed_rasterio = ObservedRasterio(paths, stages)
        stack.enter_context(patch.object(transition_raster, 'rasterio', observed_rasterio))
        stack.enter_context(patch.object(transition_raster, 'classification_raster_read_lock', lock))
        if module is artifacts:
            stack.enter_context(patch.object(artifacts, 'rasterio', observed_rasterio))
        for owner, function, stage in (
            (module, '_aligned_grid', 'analysis_grid'),
            (transition_raster.AlignedClassification, '_read_separable', 'alignment'),
            (transition_raster, '_read_general', 'alignment'),
            (module, '_accumulate_window', 'matrix_accumulation'),
            (transition_raster, '_encode_transition', 'transition_encoding'),
            (module, 'map_transition_codes', 'transition_encoding'),
            (module, 'render_artifact_visualization', 'visualization_png'),
        ):
            if stage in stages.samples and hasattr(owner, function):
                exclude = 'source_read' if stage == 'alignment' else None
                measured = stages.wrap(getattr(owner, function), stage, exclude=exclude)
                stack.enter_context(patch.object(owner, function, measured))
        yield


def pair_evidence(before, after, destination, file_evidence):
    destination.mkdir(parents=True, exist_ok=True)
    evidence = {'inputs': {}, 'stages': {}, 'gdal_cache_bytes': GDAL_CACHE_BYTES}
    phase = 'prepare_copies'
    try:
        with TemporaryDirectory(prefix='inputs-', dir=destination) as temporary:
            paths = {}
            for period, source in [('before', before), ('after', after)]:
                copy_directory = Path(temporary) / period
                copy_directory.mkdir()
                for name in ('classes', 'valid_mask'):
                    key = f'{period}_{name}_path'
                    original = source / f'{name}.tif'
                    paths[key] = copy_directory / original.name
                    copy2(original, paths[key])
                    evidence['inputs'][key] = file_evidence(paths[key]) | {'path': str(original)}

            phase = 'matrix'
            matrix_stages = StageTimes('total', 'lock_acquire', 'source_open', 'source_read', 'analysis_grid',
                                       'alignment', 'transition_encoding', 'matrix_accumulation')
            evidence['stages'][phase] = matrix_stages.samples
            with observe(transition_matrix, paths.values(), matrix_stages), matrix_stages.measure('total'):
                evidence['matrix_started_epoch_ns'] = time_ns()
                result = transition_matrix.compute_transition_matrix_m2(**paths)
                evidence['matrix_finished_epoch_ns'] = time_ns()
            evidence['matrix'] = asdict(result)
            evidence['matrix']['grid']['crs'] = str(result.grid.crs)
            evidence['matrix']['grid']['transform'] = list(result.grid.transform[:6])

            phase = 'transition_artifacts'
            map_stages = StageTimes('total', 'lock_acquire', 'source_open', 'source_read', 'alignment',
                                   'transition_encoding', 'raster_write', 'visualization_png')
            evidence['stages'][phase] = map_stages.samples
            with observe(artifacts, paths.values(), map_stages), map_stages.measure('total'):
                evidence['metadata'] = artifacts.write_change_artifacts(
                    **paths, result=result, storage_root=destination, result_id=1,
                )
                evidence['artifacts_finished_epoch_ns'] = time_ns()
            evidence['artifacts'] = {path.name: file_evidence(path) for path in sorted((destination / '1').iterdir())}
    except (OSError, ValueError) as error:
        evidence['error'] = {'stage': phase, 'type': type(error).__name__, 'message': str(error),
                             'code': getattr(error, 'error_code', None)}
    return evidence


def prepare_direct(reference, source, destination, file_evidence):
    files = {f'{period}_{name.removesuffix(".tif")}': folder / name
             for period, folder in [('reference', reference), ('source', source)]
             for name in ('classes.tif', 'valid_mask.tif')}
    evidence = {'inputs': {name: file_evidence(path) for name, path in files.items()},
                'resampling': 'nearest_target_pixel_center', 'gdal_cache_bytes': GDAL_CACHE_BYTES}
    valid_pixels = 0
    started = perf_counter()
    with bounded_gdal_cache(), ExitStack() as stack:
        datasets = {name: stack.enter_context(rasterio.open(path)) for name, path in files.items()}
        grid_source = datasets['reference_classes']
        source_classes, source_mask = datasets['source_classes'], datasets['source_valid_mask']
        transition_raster.require_raster_contract(grid_source, datasets['reference_valid_mask'], '参考')
        transition_raster.require_raster_contract(source_classes, source_mask, '原始后期')
        grid = RasterGrid(grid_source.width, grid_source.height, grid_source.crs, grid_source.transform)
        aligned = transition_raster.AlignedClassification(source_classes, source_mask, grid)
        with AtomicClassificationWriter(destination.parent, destination.name, grid) as writer:
            edge = transition_matrix.WINDOW_SIZE
            for row in range(0, grid.height, edge):
                for column in range(0, grid.width, edge):
                    window = Window(column, row, min(edge, grid.width - column), min(edge, grid.height - row))
                    values, mask = aligned.read(window)
                    writer.write(window, values, mask)
                    valid_pixels += int(mask.sum())
    return evidence | {'valid_pixels': valid_pixels, 'seconds': perf_counter() - started,
                       'grid': {'width': grid.width, 'height': grid.height, 'crs': str(grid.crs),
                                'transform': list(grid.transform[:6])},
                       'outputs': {name: file_evidence(destination / name) for name in ('classes.tif', 'valid_mask.tif')}}
