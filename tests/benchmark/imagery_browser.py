"""Opt-in A2 browser run. Use only with the disposable PostgreSQL verifier."""

from contextlib import asynccontextmanager, contextmanager, ExitStack
import asyncio
from functools import wraps
import json
import os
from pathlib import Path
import re
from secrets import token_hex
import subprocess
from time import perf_counter
from unittest.mock import patch
from uuid import uuid4
from zipfile import BadZipFile, ZipFile

import fiona
import pytest
from pypdf import PdfReader
from pypdf.errors import PdfReadError

from tests.benchmark.performance_baseline import ROOT, loopback_server
from tests.benchmark.server.events import ServerEvents, request_context


@contextmanager
def observe_imagery(events, worker, pool):
    from services.binary_change import report as binary_report, results as binary_results
    from services.change import downloads, report
    from services.exports import pdf_artifacts, pdf_requests
    from services.identification import raster
    from tests.benchmark.server.stages import observe_service_stages
    from utils.gis import classification_result_lock
    report_contexts = {}
    submit_report = pdf_requests.submit
    prepare_report = pdf_artifacts.prepare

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

    async def capture_report_acceptance(db, user, payload):
        item, created = await submit_report(db, user, payload)
        context = request_context.get()
        if created and context is not None:
            fields = {
                'kind': 'pdf_report', 'reportId': item.id, 'reportSource': item.source,
                'reportResultId': item.result_id, 'reportUnit': item.unit,
            }
            report_contexts[item.id] = context | fields
            events.emit('pdf_report_accepted', **fields)
        return item, created

    @contextmanager
    def measure_report_generation(export_id, render, progress):
        context = report_contexts.get(export_id)
        if context is None:
            with prepare_report(export_id, render, progress) as prepared:
                yield prepared
            return
        mode = 'binary' if context['reportSource'] == 'binary_change' else 'classification'
        with ExitStack() as staging:
            token = request_context.set(context)
            try:
                prepared = timed(staging.enter_context, f'{mode}_pdf_generation')(
                    prepare_report(export_id, render, progress),
                )
            finally:
                request_context.reset(token)
            yield prepared

    with ExitStack() as stack:
        stack.enter_context(observe_service_stages(events, worker, pool=pool))
        stack.enter_context(patch.object(pdf_requests, 'submit', capture_report_acceptance))
        stack.enter_context(patch.object(pdf_artifacts, 'prepare', measure_report_generation))
        for module, name, stage in [
            (report, 'read_original_thumbnail', 'classification_pdf_original_read'),
            (report, 'read_report_classification', 'classification_pdf_classification_read'),
            (report, 'build_pdf', 'classification_pdf_layout'),
            (binary_report, 'read_original_thumbnail', 'binary_pdf_original_read'),
            (binary_report, 'build_binary_pdf', 'binary_pdf_layout'),
            (binary_results, 'inspect_saved_raster', 'binary_pdf_raster_check'),
            (downloads, '_write_zip', 'zip_build'),
            (raster, 'render_classification_png', 'classification_render'),
            (raster, 'summarize_classification_area_m2', 'classification_area_scan'),
        ]:
            stack.enter_context(patch.object(module, name, timed(getattr(module, name), stage)))
        # Earlier synchronous vector exports were instrumented in the Web process.
        for module, name, stage in [
            (downloads, 'export_classification_change_vector', 'classification_vector'),
            (raster, 'export_identification_vector', 'identification_vector'),
        ]:
            if (export := getattr(module, name, None)) is not None:
                stack.enter_context(patch.object(module, name, timed(export, stage)))
        stack.enter_context(patch.object(
            classification_result_lock, 'classification_result_lock',
            lock(classification_result_lock.classification_result_lock),
        ))
        yield


def report_group_evidence(rows, business, expected):
    mode = business.split('-', 1)[0]
    start_name = 'classification_pdf_original_read_started' if mode == 'classification' else 'binary_pdf_raster_check_started'
    end_name = f'{mode}_pdf_layout_finished'
    windows = {}
    for account, identity in expected.items():
        events = [row for row in rows if row.get('business') == business and row.get('account') == account]
        if isinstance(identity, str):
            events = [row for row in events if row.get('path') == identity]
            started = start_name
        else:
            events = [
                row for row in events
                if row.get('reportSource') == identity['source'] and row.get('reportResultId') == identity['result_id']
                and row.get('reportUnit') == identity['unit']
            ]
            accepted = [row for row in events if row['event'] == 'pdf_report_accepted']
            if len(accepted) != 1 or not accepted[0].get('reportId'):
                continue
            events = [row for row in events if row.get('reportId') == accepted[0]['reportId']
                      and row['requestId'] == accepted[0]['requestId']]
            started = f'{mode}_pdf_generation_started'
        ends = [row for row in events if row['event'] == end_name and row.get('succeeded')]
        if len(ends) != 1:
            continue
        end = ends[0]
        start = next((row for row in events if row['event'] == started and row['requestId'] == end['requestId']), None)
        if start is not None and start['serverMonotonicNs'] < end['serverMonotonicNs']:
            windows[account] = {'request_id': end['requestId'], 'started_monotonic_ns': start['serverMonotonicNs'],
                                'finished_monotonic_ns': end['serverMonotonicNs']}
    changes = [(window[key], delta) for window in windows.values()
               for key, delta in [('started_monotonic_ns', 1), ('finished_monotonic_ns', -1)]]
    active = maximum = 0
    for _, change in sorted(changes):
        active += change
        maximum = max(maximum, active)
    return {'windows': windows, 'max_concurrent_layout_windows': maximum,
            'missing_or_unmatched_accounts': sorted(expected.keys() - windows.keys())}


def coactivity(stream_path, group=None):
    with stream_path.open(encoding='utf-8') as stream:
        rows = [json.loads(line) for line in stream]
    by_request = {}
    for row in rows:
        if 'requestId' in row:
            by_request.setdefault(row['requestId'], []).append(row)
    result = {'pdf_generation': {}, 'overlap': {}, 'overlap_coverage': {}}
    for name in ('classification-pdf-new', 'classification-pdf-close-reopen', 'binary-pdf-new'):
        layouts = [row for row in rows if row.get('business') == name and row['event'] in
                   ('classification_pdf_layout_finished', 'binary_pdf_layout_finished')]
        result['pdf_generation'][name] = layouts
    for label, probe, heavy, started, finished, path in (
        ('history-during-pdf', 'history-during-pdf', 'classification-pdf-close-reopen', 'classification_pdf_original_read_started',
         'classification_pdf_layout_finished', r'^/api/change-results/history/\d+$'),
        ('history-list-during-pdf', 'history-during-pdf', 'classification-pdf-close-reopen', 'classification_pdf_original_read_started',
         'classification_pdf_layout_finished', r'^/api/change-results/history(?:/unified)?$'),
        ('task-progress-during-pdf', 'task-progress-during-pdf', 'classification-pdf-close-reopen', 'classification_pdf_original_read_started',
         'classification_pdf_layout_finished', r'^/api/change-results/[a-f0-9-]{36}$'),
        ('existing-map-during-transition', 'existing-map-during-transition', 'transition-map-new', 'business_artifact_publish_started',
         'business_artifact_publish_finished', r'^/api/identification-results/[a-f0-9]{32}/render$'),
        ('same-file-map-during-transition', 'same-file-map-during-transition', 'transition-map-new', 'business_artifact_publish_started',
         'business_artifact_publish_finished', r'^/api/identification-results/[a-f0-9]{32}/render$'),
    ):
        windows = []
        for events in by_request.values():
            relevant = [row for row in events if row['business'] == heavy]
            work_start = (
                'classification_pdf_generation_started'
                if any(row['event'] == 'pdf_report_accepted' for row in relevant)
                else started
            )
            start = next((row['serverMonotonicNs'] for row in relevant if row['event'] == work_start), None)
            finish = next((row['serverMonotonicNs'] for row in relevant if row['event'] == finished), None)
            if start is not None and finish is not None:
                windows.append((start, finish))
        selected = [row for row in rows if row.get('business') == probe and row['event'] == 'request_received'
                    and re.fullmatch(path, row['path'])]
        result['overlap'][label] = [row | {'during_heavy_stage': any(
            start <= row['serverMonotonicNs'] <= finish for start, finish in windows
        )} for row in selected]
        count = sum(row['during_heavy_stage'] for row in result['overlap'][label])
        result['overlap_coverage'][label] = {'requests': len(selected), 'during_heavy_stage': count,
                                              'status': 'observed' if count else 'unverified'}
    if group is not None:
        business, expected = group
        result['pdf_group'] = report_group_evidence(rows, business, expected)
    return result


def verify_downloads(output, expected):
    results = {}
    for name, marker in expected.items():
        path = output / name
        if not path.is_file():
            results[name] = {'status': 'missing'}
            continue
        evidence = {'bytes': path.stat().st_size}
        try:
            if path.suffix == '.pdf':
                pdf = PdfReader(path)
                if not any(marker in page.extract_text() for page in pdf.pages):
                    raise ValueError('PDF 正文缺少预期标题或报告内容')
                evidence['pages'] = len(pdf.pages)
            elif path.suffix == '.zip':
                with ZipFile(path) as archive:
                    members = archive.namelist()
                    if members != ['transition.tif', 'visualization.png', 'legend.json'] or archive.testzip() is not None:
                        raise ValueError('ZIP 成员或 CRC 不匹配')
                    evidence['members'] = members
            else:
                with fiona.open(path) as vector:
                    if vector.schema['geometry'] not in {'Polygon', 'MultiPolygon'}:
                        raise ValueError('GeoPackage 缺少多边形图层')
                    evidence['features'] = len(vector)
        except (OSError, ValueError, PdfReadError, BadZipFile, fiona.errors.FionaError) as error:
            results[name] = evidence | {'status': 'failed', 'type': type(error).__name__, 'message': str(error)}
        else:
            results[name] = evidence | {'status': 'passed'}
    return results


@pytest.mark.postgres
@pytest.mark.usefixtures('isolated_postgres')
def test_collect_imagery_browser(monkeypatch, tmp_path):
    config_path = Path(os.environ['A2_IMAGERY_CONFIG']).resolve()
    config = json.loads(config_path.read_text(encoding='utf-8'))
    report_group = config.get('report_group')
    classification_reads = config.get('classification_reads')
    if 'classification_reads' in config:
        if type(classification_reads) is not int or classification_reads < 1:
            raise ValueError('classification_reads 应为每组样本数，取正整数')
        if report_group is not None:
            raise ValueError('classification_reads 与 report_group 应分开运行')
    if report_group not in (None, 'classification', 'binary'):
        raise ValueError('report_group 应为 classification 或 binary')
    if report_group == 'binary' and 'binary' not in config:
        raise ValueError('二值 PDF 组需要固定的二值成果配置')
    output = Path(config['output']).resolve()
    output.mkdir(parents=True, exist_ok=False)
    if report_group != 'binary':
        config['pair'] = json.loads(Path(config['pair_evidence']).read_text(encoding='utf-8'))
    artifacts, classifications = tmp_path / 'artifacts', tmp_path / 'classifications'
    for key, directory in (('CHANGE_RESULT_ARTIFACT_DIR', artifacts), ('CLASSIFICATION_RESULT_DIR', classifications),
                           ('CHANGE_INPUT_SNAPSHOT_DIR', tmp_path / 'snapshots'), ('MODEL_ASSET_DIR', tmp_path / 'models'),
                           ('PDF_EXPORT_DIR', tmp_path / 'pdf-exports')):
        monkeypatch.setenv(key, str(directory))
    for key, value in (('PYTHON_DOTENV_DISABLED', '1'), ('SQL_ECHO', 'false'), ('JWT_SECRET_KEY', token_hex(32)),
                       ('JWT_ALGORITHM', 'HS256'), ('JWT_ACCESS_TOKEN_EXPIRE_HOURS', '1'),
                       ('GEOSERVER_URL', 'http://127.0.0.1:1/geoserver'), ('GEOSERVER_WORKSPACE', 'a2-disposable')):
        monkeypatch.setenv(key, value)

    from config.db_config import AsyncSessionLocal, async_engine
    from inference_worker.worker import InferenceWorker
    from main import app
    from services.model.storage import get_model_asset_store
    from tests.benchmark.imagery_history_fixtures import load_originals, seed_binary_asset, seed_history_assets, seed_progress_inputs
    from tests.benchmark.server.fixtures import SyntheticContainer, seed_accounts

    fixture = {'runId': uuid4().hex, 'port': config['port'], 'frontend': config['frontend'],
               'maps': config.get('maps', True), 'serverPid': os.getpid(),
               'resourcePython': config.get('resource_python'), 'downloads': config.get('downloads', False),
               'reportGroup': report_group, 'reports': config.get('reports', True)}
    browser_script = 'imagery_browser.mjs'
    browser_output = output
    if classification_reads is not None:
        browser_script = 'classification_read_browser.mjs'
        browser_output = output / 'classification-read.json'
        fixture.update(classificationReads=classification_reads, reports=False, downloads=False)
    store = get_model_asset_store()
    worker = InferenceWorker(AsyncSessionLocal, store, SyntheticContainer(), tmp_path / 'jobs', classifications)
    original = app.router.lifespan_context

    async def prepare():
        try:
            original_paths = tuple(Path(value).resolve() for value in config['originals'])
            count = 10 if report_group else 2
            accounts = await seed_accounts(AsyncSessionLocal, store, count, tmp_path, original_paths)
            for account in accounts:
                if report_group == 'binary':
                    originals = await load_originals(AsyncSessionLocal, account)
                    await seed_binary_asset(AsyncSessionLocal, account, config, originals)
                else:
                    originals = await seed_history_assets(
                        AsyncSessionLocal, account, config, artifacts, classifications,
                        scan_before_area=classification_reads is not None and account is accounts[0],
                    )
                    if report_group is None and fixture['reports'] and account is accounts[0] and 'binary' in config:
                        await seed_binary_asset(AsyncSessionLocal, account, config, originals)
            if report_group is None and fixture['reports']:
                await seed_progress_inputs(AsyncSessionLocal, accounts[1], tmp_path)
            fixture['accounts'] = accounts
        finally:
            await async_engine.dispose()

    @asynccontextmanager
    async def lifespan(application):
        try:
            async with original(application):
                yield
        finally:
            await async_engine.dispose()

    asyncio.run(prepare())
    monkeypatch.setattr(app.router, 'lifespan_context', lifespan)
    monkeypatch.chdir(tmp_path)
    # Pass disposable credentials through stdin. The recorded logs contain only account aliases and request IDs.
    with (output / 'server.jsonl').open('x', encoding='utf-8', newline='\n') as stream:
        events = ServerEvents(fixture['runId'], stream)
        with observe_imagery(events, worker, async_engine.sync_engine.pool), loopback_server(events.wrap(app)) as api_origin:
            result = subprocess.run([config.get('node', 'node'), str(ROOT / 'tests/benchmark' / browser_script), str(browser_output)],
                                    input=json.dumps(fixture | {'apiOrigin': api_origin}), encoding='utf-8', check=False)
    if classification_reads is not None:
        assert result.returncode == 0, f'浏览器退出码 {result.returncode}，原始证据 {output}'
        return
    pdfs = {}
    if fixture['reports']:
        pdfs = {'classification-pdf-new': '变化检测结果报告', 'classification-pdf-close-reopen': '变化检测结果报告'}
        if 'binary' in config:
            pdfs['binary-pdf-new'] = '黑白变化图'
    expected = {f'{name}.pdf': marker for name, marker in pdfs.items()}
    group = None
    if report_group:
        business = f'{report_group}-pdf-ten'
        if report_group == 'classification':
            reports = {account['alias']: {'source': 'classification_change', 'result_id': str(account['historyResultId']),
                                           'unit': 'ha'} for account in fixture['accounts']}
            marker = '变化检测结果报告'
        else:
            reports = {account['alias']: {'source': 'binary_change', 'result_id': account['binaryTaskId'], 'unit': 'ha'}
                       for account in fixture['accounts']}
            marker = '黑白变化图'
        group = business, reports
        expected = {f'{business}-{alias}.pdf': marker for alias in reports}
    elif fixture['downloads']:
        expected |= {'zip-history.zip': None, 'vector-history.gpkg': None}
        if fixture['maps']:
            expected['zip-current.zip'] = None
    files = verify_downloads(output, expected)
    (output / 'download-verification.json').write_text(json.dumps(files, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    concurrent = coactivity(output / 'server.jsonl', group)
    (output / 'coactivity.json').write_text(json.dumps(concurrent, indent=2, ensure_ascii=False) + '\n', encoding='utf-8')
    missing_layouts = (concurrent['pdf_group']['missing_or_unmatched_accounts'] if group else
                       [name for name in pdfs if sum(row['succeeded'] for row in concurrent['pdf_generation'][name]) != 1])
    invalid_files = [name for name, details in files.items() if details['status'] != 'passed']
    assert not (result.returncode or missing_layouts or invalid_files), (
        f'浏览器退出码 {result.returncode}，缺少排版 {missing_layouts}，文件校验未通过 {invalid_files}，原始证据 {output}'
    )
