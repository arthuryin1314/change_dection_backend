"""Opt-in A2 browser run. Use only with the disposable PostgreSQL verifier."""

from contextlib import asynccontextmanager, contextmanager, ExitStack
from functools import wraps
import json
import os
from pathlib import Path
from secrets import token_hex
import subprocess
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4
from zipfile import ZipFile

import fiona
import pytest
from pypdf import PdfReader

from tests.benchmark.performance_baseline import ROOT, loopback_server
from tests.benchmark.server.events import ServerEvents


@contextmanager
def observe_imagery(events, worker, pool):
    from services.binary_change import report as binary_report, results as binary_results
    from services.change import artifacts, downloads, report, transition_matrix
    from services.identification import raster
    from tests.benchmark.server.stages import observe_service_stages
    from utils.gis import classification_storage

    def timed(original, name):
        @wraps(original)
        def measured(*args, **kwargs):
            started = perf_counter()
            events.emit(name + '_started')
            result = None
            try:
                result = original(*args, **kwargs)
                return result
            finally:
                events.emit(name + '_finished', seconds=perf_counter() - started, succeeded=result is not None)
        return measured

    def lock(original):
        @contextmanager
        def measured(directory, *args, **kwargs):
            started = perf_counter()
            result_id = Path(directory).name
            with ExitStack() as stack:
                try:
                    stack.enter_context(original(directory, *args, **kwargs))
                except TimeoutError:
                    events.emit('classification_lock_acquire', seconds=perf_counter() - started, outcome='timeout',
                                classificationResultId=result_id)
                    raise
                events.emit('classification_lock_acquire', seconds=perf_counter() - started, outcome='acquired',
                            classificationResultId=result_id)
                yield
        return measured

    with ExitStack() as stack:
        stack.enter_context(observe_service_stages(events, worker, pool=pool))
        for module, name, stage in [
            (report, 'read_report_rgb', 'classification_pdf_original_read'),
            (report, 'read_report_classification', 'classification_pdf_classification_read'),
            (report, 'build_pdf', 'classification_pdf_layout'),
            (binary_report, 'read_report_rgb', 'binary_pdf_original_read'),
            (binary_report, 'resolve_content_sha256', 'binary_pdf_digest'),
            (binary_report, 'build_binary_pdf', 'binary_pdf_layout'),
            (binary_results, 'summarize_binary_areas', 'binary_pdf_area'),
            (downloads, '_write_zip', 'zip_build'),
            (downloads, 'export_classification_change_vector', 'classification_vector'),
            (raster, 'render_classification_png', 'classification_render'),
        ]:
            stack.enter_context(patch.object(module, name, timed(getattr(module, name), stage)))
        for module in (report, raster, classification_storage, artifacts, transition_matrix):
            stack.enter_context(patch.object(module, 'classification_result_lock', lock(module.classification_result_lock)))
        yield


def coactivity(stream_path):
    with stream_path.open(encoding='utf-8') as stream:
        rows = [json.loads(line) for line in stream]
    by_request = {}
    for row in rows:
        if 'requestId' in row:
            by_request.setdefault(row['requestId'], []).append(row)
    result = {'pdf_generation': {}, 'overlap': {}}
    for name in ('classification-pdf-new', 'classification-pdf-close-reopen', 'binary-pdf-new'):
        layouts = [row for row in rows if row.get('business') == name and row['event'] in
                   ('classification_pdf_layout_finished', 'binary_pdf_layout_finished')]
        result['pdf_generation'][name] = layouts
    for probe, heavy, started, finished in (
        ('history-progress-during-pdf', 'classification-pdf-close-reopen', 'classification_pdf_original_read_started',
         'classification_pdf_layout_finished'),
        ('existing-map-during-transition', 'transition-map-new', 'business_artifact_publish_started',
         'business_artifact_publish_finished'),
        ('same-file-map-during-transition', 'transition-map-new', 'business_artifact_publish_started',
         'business_artifact_publish_finished'),
    ):
        windows = []
        for events in by_request.values():
            relevant = [row for row in events if row['business'] == heavy]
            start = next((row['serverMonotonicNs'] for row in relevant if row['event'] == started), None)
            finish = next((row['serverMonotonicNs'] for row in relevant if row['event'] == finished), None)
            if start is not None and finish is not None:
                windows.append((start, finish))
        selected = [row for row in rows if row.get('business') == probe and row['event'] == 'request_received' and
                    (row['path'].startswith('/api/change-results') if probe.startswith('history') else row['path'].endswith('/render'))]
        result['overlap'][probe] = [row | {'during_heavy_stage': any(
            start <= row['serverMonotonicNs'] <= finish for start, finish in windows
        )} for row in selected]
    return result


@pytest.mark.postgres
@pytest.mark.usefixtures('isolated_postgres')
def test_collect_imagery_browser(monkeypatch, tmp_path):
    config_path = Path(os.environ['A2_IMAGERY_CONFIG']).resolve()
    config = json.loads(config_path.read_text(encoding='utf-8'))
    output = Path(config['output']).resolve()
    output.mkdir(parents=True, exist_ok=False)
    config['pair'] = json.loads(Path(config['pair_evidence']).read_text(encoding='utf-8'))
    artifacts, classifications = tmp_path / 'artifacts', tmp_path / 'classifications'
    for key, directory in (('CHANGE_RESULT_ARTIFACT_DIR', artifacts), ('CLASSIFICATION_RESULT_DIR', classifications),
                           ('CHANGE_INPUT_SNAPSHOT_DIR', tmp_path / 'snapshots'), ('MODEL_ASSET_DIR', tmp_path / 'models')):
        monkeypatch.setenv(key, str(directory))
    for key, value in (('PYTHON_DOTENV_DISABLED', '1'), ('SQL_ECHO', 'false'), ('JWT_SECRET_KEY', token_hex(32)),
                       ('JWT_ALGORITHM', 'HS256'), ('JWT_ACCESS_TOKEN_EXPIRE_HOURS', '1'),
                       ('GEOSERVER_URL', 'http://127.0.0.1:1/geoserver'), ('GEOSERVER_WORKSPACE', 'a2-disposable')):
        monkeypatch.setenv(key, value)

    from config.db_config import AsyncSessionLocal, async_engine
    from inference_worker.worker import InferenceWorker
    from main import app
    from services.model.storage import get_model_asset_store
    from tests.benchmark.imagery_history_fixtures import seed_binary_asset, seed_history_assets
    from tests.benchmark.server.fixtures import SyntheticContainer, seed_accounts

    fixture = {'runId': uuid4().hex, 'port': config['port'], 'frontend': config['frontend'],
               'maps': config.get('maps', True), 'serverPid': os.getpid(),
               'resourcePython': config.get('resource_python'), 'downloads': config.get('downloads', False)}
    store = get_model_asset_store()
    worker = InferenceWorker(AsyncSessionLocal, store, SyntheticContainer(), tmp_path / 'jobs', classifications)
    original = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        try:
            async with original(application):
                original_paths = tuple(Path(value).resolve() for value in config['originals'])
                accounts = await seed_accounts(AsyncSessionLocal, store, 2, tmp_path, original_paths)
                for account in accounts:
                    originals = await seed_history_assets(AsyncSessionLocal, account, config, artifacts, classifications)
                    if account is accounts[0] and 'binary' in config:
                        await seed_binary_asset(AsyncSessionLocal, account, config, originals)
                fixture['accounts'] = accounts
                yield
        finally:
            await async_engine.dispose()

    monkeypatch.setattr(app.router, 'lifespan_context', lifespan)
    monkeypatch.chdir(tmp_path)
    # Pass disposable credentials through stdin. The recorded logs contain only account aliases and request IDs.
    with (output / 'server.jsonl').open('x', encoding='utf-8', newline='\n') as stream:
        events = ServerEvents(fixture['runId'], stream)
        with observe_imagery(events, worker, async_engine.sync_engine.pool), loopback_server(events.wrap(app)) as api_origin:
            result = subprocess.run([config.get('node', 'node'), str(ROOT / 'tests/benchmark/imagery_browser.mjs'), str(output)],
                                    input=json.dumps(fixture | {'apiOrigin': api_origin}), encoding='utf-8', check=False)
    concurrent = coactivity(output / 'server.jsonl')
    (output / 'coactivity.json').write_text(json.dumps(concurrent, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    assert not result.returncode, f'浏览器采集记录：{output / "browser.json"}'
    pdfs = {'classification-pdf-new': '变化检测结果报告', 'classification-pdf-close-reopen': '变化检测结果报告'}
    if 'binary' in config:
        pdfs['binary-pdf-new'] = '黑白变化图'
    for name, marker in pdfs.items():
        pdf = PdfReader(output / f'{name}.pdf')
        assert any(marker in page.extract_text() for page in pdf.pages), name
        assert any(row['succeeded'] for row in concurrent['pdf_generation'][name]), name
    if fixture['downloads']:
        names = ['zip-history', 'zip-current'] if fixture['maps'] else ['zip-history']
        for name in names:
            with ZipFile(output / f'{name}.zip') as archive:
                assert archive.namelist() == ['transition.tif', 'visualization.png', 'legend.json']
                assert archive.testzip() is None
        with fiona.open(output / 'vector-history.gpkg') as vector:
            assert vector.schema['geometry'] in {'Polygon', 'MultiPolygon'}
