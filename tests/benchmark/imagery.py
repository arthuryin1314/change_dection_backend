"""Collect reproducible raster metadata and spatial processing timings for A2."""

from argparse import ArgumentParser, ArgumentTypeError
from datetime import datetime, timezone
import json
from pathlib import Path
from time import perf_counter

import numpy as np
import rasterio

from utils.content_hash import resolve_stable_content_sha256
from utils.gis.gdal_cache import bounded_gdal_cache


def file_evidence(path):
    started = perf_counter()
    sha256, identity = resolve_stable_content_sha256(path)
    return {'path': str(path), 'sha256': sha256, 'bytes': identity.size, 'sha256_seconds': perf_counter() - started}


def raster_inventory(path, binary_mask):
    started = perf_counter()
    file = file_evidence(path)
    with bounded_gdal_cache(), rasterio.open(path) as dataset:
        sidecars = [file_evidence(Path(name)) for name in dataset.files if Path(name).resolve() != path]
        valid_pixels = invalid_pixels = other_pixels = 0
        mask_started = perf_counter()
        for _, window in dataset.block_windows(1):
            if binary_mask:
                values = dataset.read(1, window=window)
                valid = int(np.count_nonzero(values == 1))
                invalid = int(np.count_nonzero(values == 0))
                other_pixels += values.size - valid - invalid
            else:
                values = dataset.dataset_mask(window=window)
                valid = int(np.count_nonzero(values))
                invalid = values.size - valid
            valid_pixels += valid
            invalid_pixels += invalid
        return {
            'file': file,
            'sidecars': sidecars,
            'grid': {'width': dataset.width, 'height': dataset.height,
                     'crs': dataset.crs.to_string() if dataset.crs else None,
                     'crs_wkt': dataset.crs.to_wkt() if dataset.crs else None,
                     'transform': list(dataset.transform[:6]), 'bounds': list(dataset.bounds),
                     'resolution': list(dataset.res)},
            'dtypes': list(dataset.dtypes),
            'nodata_by_band': [str(value) if value is not None and not np.isfinite(value) else value
                               for value in dataset.nodatavals],
            'block_shapes': dataset.block_shapes,
            'overview_factors_by_band': [dataset.overviews(index) for index in dataset.indexes],
            'mask': {'method': 'binary_0_1' if binary_mask else 'gdal_dataset_mask',
                     'flags_by_band': [[flag.name for flag in flags] for flags in dataset.mask_flag_enums],
                     'valid_pixels': valid_pixels, 'invalid_pixels': invalid_pixels, 'other_pixels': other_pixels,
                     'scan_seconds': perf_counter() - mask_started},
            'elapsed_seconds': perf_counter() - started,
        }


def write_evidence(output, data):
    with output.open('x', encoding='utf-8', newline='\n') as stream:
        json.dump({'utc': datetime.now(timezone.utc).isoformat(), 'rasterio': rasterio.__version__,
                   'gdal': rasterio.__gdal_version__, **data}, stream, indent=2, ensure_ascii=False, allow_nan=False)
        stream.write('\n')


def labelled_path(value):
    label, separator, path = value.partition('=')
    if not label or not separator or not path:
        raise ArgumentTypeError('使用 LABEL=PATH 指定栅格')
    return label, Path(path).resolve()


def main():
    parser = ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest='command', required=True)
    inventory = commands.add_parser('inventory')
    inventory.add_argument('--raster', type=labelled_path, action='append', default=[])
    inventory.add_argument('--binary-mask', type=labelled_path, action='append', default=[])
    inventory.add_argument('--output', type=Path, required=True)
    pair = commands.add_parser('pair')
    pair.add_argument('--before', type=Path, required=True)
    pair.add_argument('--after', type=Path, required=True)
    pair.add_argument('--artifacts', type=Path, required=True)
    pair.add_argument('--output', type=Path, required=True)
    align = commands.add_parser('prepare-direct')
    align.add_argument('--reference', type=Path, required=True)
    align.add_argument('--source', type=Path, required=True)
    align.add_argument('--aligned', type=Path, required=True)
    align.add_argument('--output', type=Path, required=True)
    exports = commands.add_parser('exports')
    exports.add_argument('--pair-evidence', type=Path, required=True)
    exports.add_argument('--artifacts', type=Path, required=True)
    exports.add_argument('--downloads', type=Path, required=True)
    exports.add_argument('--zip', action='store_true')
    exports.add_argument('--vector', action='store_true')
    exports.add_argument('--output', type=Path, required=True)
    args = parser.parse_args()

    if args.output.exists():
        parser.error(f'证据文件已存在：{args.output}')
    if args.command == 'prepare-direct':
        from tests.benchmark.imagery_pair import prepare_direct

        if args.aligned.exists():
            parser.error(f'对齐结果路径已存在：{args.aligned}')
        evidence = prepare_direct(args.reference.resolve(), args.source.resolve(), args.aligned.resolve(), file_evidence)
        write_evidence(args.output, evidence)
        return 0
    if args.command == 'pair':
        from tests.benchmark.imagery_pair import pair_evidence

        evidence = pair_evidence(args.before.resolve(), args.after.resolve(), args.artifacts.resolve(), file_evidence)
        write_evidence(args.output, evidence)
        return int('error' in evidence)
    if args.command == 'exports':
        from tests.benchmark.imagery_exports import export_evidence

        if not (args.zip or args.vector):
            parser.error('至少选择一项导出：--zip 或 --vector')
        evidence = export_evidence(args.pair_evidence.resolve(), args.artifacts.resolve(), args.downloads.resolve(),
                                   zip_archive=args.zip, vector=args.vector, file_evidence=file_evidence)
        write_evidence(args.output, evidence)
        return int(bool(evidence['errors']))

    paths = [(label, path, False) for label, path in args.raster] + [
        (label, path, True) for label, path in args.binary_mask
    ]
    if not paths or len(paths) != len({label for label, _, _ in paths}):
        parser.error('至少需要一个栅格，所有栅格标签必须唯一')
    rasters = {}
    errors = {}
    for label, path, binary_mask in paths:
        try:
            result = raster_inventory(path, binary_mask)
        except (OSError, ValueError) as error:
            errors[label] = {'type': type(error).__name__, 'message': str(error), 'path': str(path)}
        else:
            rasters[label] = result
            if result['mask']['other_pixels']:
                errors[label] = {'type': 'InvalidBinaryMask', 'message': '有效掩膜必须只包含 0/1', 'path': str(path)}
    write_evidence(args.output, {'rasters': rasters, 'errors': errors})
    return int(bool(errors))


if __name__ == '__main__':
    raise SystemExit(main())
