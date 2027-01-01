"""Measure downloads from one fixed set of saved transition artifacts."""

import json
import os
from pathlib import Path
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch
from zipfile import ZipFile

from affine import Affine
import fiona

from services.change.artifacts import ARTIFACT_FILES
from services.change.downloads import ChangeZipSource
from services.change.errors import ChangeResultError
from services.change.vector_export import export_classification_change_vector
from services.exports import change_zip_artifacts
from utils.gis.classification_storage import RasterGrid


def export_evidence(pair, artifacts, destination, *, zip_archive, vector, file_evidence):
    manifest = json.loads(pair.read_text(encoding='utf-8'))
    metadata = manifest['metadata']
    for file in manifest['artifacts'].values():
        source = artifacts / '1' / Path(file['path']).name
        if file_evidence(source)['sha256'] != file['sha256']:
            raise ValueError(f'制图成果与采集记录不一致：{source}')
    grid_data = manifest['matrix']['grid']
    grid = RasterGrid(grid_data['width'], grid_data['height'], grid_data['crs'], Affine(*grid_data['transform']))
    destination.mkdir(parents=True, exist_ok=False)
    evidence = {'pair': str(pair), 'errors': {}}
    if zip_archive:
        started = perf_counter()
        try:
            with TemporaryDirectory(dir=destination) as work, patch.dict(os.environ, {
                'CHANGE_RESULT_ARTIFACT_DIR': str(artifacts), 'CHANGE_ZIP_EXPORT_DIR': work,
            }):
                with change_zip_artifacts.prepare(1, ChangeZipSource(1, metadata, grid), lambda _: None) as prepared:
                    prepared.publish()
                elapsed = perf_counter() - started
                path = change_zip_artifacts.product(1).replace(destination / 'change-result-1.zip')
            with ZipFile(path) as result:
                members = result.namelist()
                bad_member = result.testzip()
            expected = [item[0] for item in ARTIFACT_FILES.values()]
            if members != expected or bad_member is not None:
                raise ValueError('ZIP 成员名称或 CRC 校验失败')
            evidence['zip'] = {'file': file_evidence(path), 'members': members, 'seconds': elapsed}
        except (OSError, ValueError, ChangeResultError) as error:
            evidence['errors']['zip'] = {'type': type(error).__name__, 'message': str(error),
                                         'seconds': perf_counter() - started}
    if vector:
        started = perf_counter()
        try:
            path = export_classification_change_vector(artifacts / '1' / 'transition.tif', destination, 'gpkg', grid)
            elapsed = perf_counter() - started
            with fiona.open(path) as result:
                features = len(result)
            evidence['vector'] = {'file': file_evidence(path), 'features': features, 'seconds': elapsed}
        except (OSError, ValueError, ChangeResultError) as error:
            evidence['errors']['vector'] = {'type': type(error).__name__, 'message': str(error),
                                            'seconds': perf_counter() - started}
    return evidence
