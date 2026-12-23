"""Measure shared middle-year work over real HTTP and a disposable PostgreSQL database."""

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import date
import json
import os
from pathlib import Path
from secrets import token_hex
from threading import Event
from time import monotonic, sleep
from uuid import uuid4

import httpx
import numpy as np
import pytest
import rasterio
from rasterio.warp import transform_bounds
from rasterio.windows import Window

from tests.benchmark.imagery import file_evidence, write_evidence
from tests.benchmark.performance_baseline import loopback_server, login
from tests.benchmark.server.fixtures import SyntheticContainer, seed_accounts
from utils.content_hash import resolve_stable_content_sha256
from utils.gis.gdal_cache import bounded_gdal_cache


CHANGE = '/api/change-results'
IDENTIFICATION = '/api/identification-results'


def construct_earlier(original, output, window):
    output.parent.mkdir(parents=True, exist_ok=True)
    with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=True), rasterio.open(original) as source:
        values = source.read(window=window)
        mask = source.read_masks(1, window=window)
        valid = mask != 0
        count = int(np.count_nonzero(valid))
        if values.dtype != np.uint8 or not count:
            raise ValueError('构造样例需要非空的 8 位有效输入窗口')
        # The A1 adapter uses value // 42 and supports classes 0 through 5.
        values[0][valid] = np.minimum(values[0][valid] ^ np.uint8(128), np.uint8(251))
        profile = dict(source.profile, width=int(window.width), height=int(window.height),
                       transform=source.window_transform(window))
        with rasterio.open(output, 'w', **profile) as target:
            target.write(values)
            target.write_mask(mask)
            target_crs = target.crs
            bounds = list(target.bounds)
    return {'kind': 'constructed_from_2024', 'parent_window': list(window.flatten()),
            'operation': 'xor_128_then_cap_at_251_on_valid_first_band', 'changed_band_1_valid_pixels': count, 'valid_pixels': count,
            'bounds': bounds, 'crs': target_crs.to_string()}


def runner_output(classes_path, mask_path, output):
    valid_pixels = 0
    with bounded_gdal_cache(), rasterio.open(classes_path) as classes, rasterio.open(mask_path) as valid:
        profile = dict(classes.profile, nodata=255)
        with rasterio.open(output, 'w', **profile) as target:
            for _, window in classes.block_windows(1):
                mask = valid.read(1, window=window) == 1
                labels = classes.read(1, window=window)
                target.write(np.where(mask, labels, np.uint8(255)), 1, window=window)
                valid_pixels += int(np.count_nonzero(mask))
    return valid_pixels


class ArchivedOutputContainer(SyntheticContainer):
    """Hold the shared job at the test container boundary and supply saved full-size output."""

    def __init__(self, years, archived):
        self.years, self.archived = years, archived
        self.entered_shared = Event()
        self.release_shared = Event()
        self.calls = []

    def validate(self, manifest, digest, workspace, name, *, source_path, cleanup_on_exit, on_inference_started):
        year = self.years[resolve_stable_content_sha256(source_path)[0]]
        self.calls.append({'year': year, 'started_monotonic': monotonic()})
        if year == '2023':
            return super().validate(manifest, digest, workspace, name, source_path=source_path,
                                    cleanup_on_exit=cleanup_on_exit, on_inference_started=on_inference_started)
        on_inference_started()
        if year == '2024':
            self.entered_shared.set()
            if not self.release_shared.wait(120):
                raise RuntimeError('等待并行请求进入共享作业的期限已过')
        source, valid_pixels = self.archived[year]
        output = workspace / 'output'
        output.mkdir()
        (output / 'mask.tif').hardlink_to(source)
        return {'valid_pixels': valid_pixels}, 'archived-output-fixture'


def submit_pair(client, pair, before, after, model):
    pair['request_id'] = str(uuid4())
    pair['status_checks'] = []
    response = client.post(CHANGE, json={'request_id': pair['request_id'], 'before_image_id': before,
                                         'after_image_id': after, 'model_id': model})
    pair['acceptance_http_status'] = response.status_code
    response.raise_for_status()
    pair['acceptance'] = response.json()['data']
    assert response.status_code == 202 and pair['acceptance']['request_id'] == pair['request_id']


def status_pair(client, pair):
    response = client.get(f'{CHANGE}/{pair["request_id"]}')
    data = response.json().get('data')
    point = {'http_status': response.status_code, 'monotonic': monotonic(),
             'status': None if data is None else data['status'], 'phase': None if data is None else data['phase'],
             'periods': None if data is None else data.get('periods')}
    pair['status_checks'].append(point)
    response.raise_for_status()
    assert data['request_id'] == pair['request_id']
    if response.status_code == 200:
        pair['result'] = data
    return point


def prepare_earlier_classification(client, image_id, model_id, evidence):
    receipt = client.post(IDENTIFICATION, json={'image_id': image_id, 'model_id': model_id})
    receipt.raise_for_status()
    result_id = receipt.json()['data']['result_id']
    evidence.update(result_id=result_id, accepted_http_status=receipt.status_code, status_checks=[])
    deadline = monotonic() + 30
    while monotonic() < deadline:
        response = client.get(f'{IDENTIFICATION}/{result_id}')
        response.raise_for_status()
        state = response.json()['data']['status']
        evidence['status_checks'].append({'http_status': response.status_code, 'status': state, 'monotonic': monotonic()})
        if state == 'SUCCEEDED':
            return
        assert state == 'PROCESSING', f'构造 2023 单期预备失败：{state}'
        sleep(0.2)
    raise RuntimeError('构造 2023 单期预备超时')


def public_change_commands(document):
    return sorted(f'{method.upper()} {path}' for path, entry in document['paths'].items()
                  if path.startswith(CHANGE) for method in entry if method in {'post', 'put', 'patch', 'delete'})


def stop_capability(commands):
    routes = [command for command in commands if command.endswith(('/cancel', '/stop'))]
    return {'status': 'route_present_requires_acceptance' if routes else 'unsupported', 'routes': routes,
            'stop_attempted': False, 'followup': ['D10 (#91)', 'D11 (#94)']}


@pytest.mark.postgres
@pytest.mark.usefixtures('isolated_postgres')
def test_same_owner_and_model_shares_running_middle_year_through_http(monkeypatch, tmp_path):
    output = Path(os.environ['A2_IMAGERY_SHARED_OUTPUT']).resolve()
    inventory_path = Path(os.environ['A2_IMAGERY_SHARED_INVENTORY']).resolve()
    inventory = json.loads(inventory_path.read_text(encoding='utf-8'))['rasters']
    for key, directory in (('CHANGE_RESULT_ARTIFACT_DIR', 'artifacts'), ('CLASSIFICATION_RESULT_DIR', 'classifications'),
                           ('CHANGE_INPUT_SNAPSHOT_DIR', 'snapshots'), ('MODEL_ASSET_DIR', 'models')):
        monkeypatch.setenv(key, str(tmp_path / directory))
    for key, value in (('PYTHON_DOTENV_DISABLED', '1'), ('SQL_ECHO', 'false'), ('JWT_SECRET_KEY', token_hex(32)),
                       ('JWT_ALGORITHM', 'HS256'), ('JWT_ACCESS_TOKEN_EXPIRE_HOURS', '1'),
                       ('GEOSERVER_URL', 'http://127.0.0.1:1/geoserver'), ('GEOSERVER_WORKSPACE', 'a2-disposable')):
        monkeypatch.setenv(key, value)

    from sqlalchemy import select

    from config.db_config import AsyncSessionLocal, async_engine
    from crud.image.records import get_image_by_id
    from inference_worker.worker import InferenceWorker
    from main import app
    from models.classification_results import ClassificationResult
    from models.images import Image
    from models.inference_jobs import InferenceJob
    from services.model.storage import get_model_asset_store

    evidence = {'input_inventory': str(inventory_path), 'inference': 'real Worker with archived 2024/2025 and synthetic 2023 container outputs',
                'images': {}, 'pairs': [{'label': '2023-to-2024'}, {'label': '2024-to-2025'}]}
    fixture = {}
    original_lifespan = app.router.lifespan_context
    store = get_model_asset_store()
    archived, years = {}, {}
    runtime = ArchivedOutputContainer(years, archived)
    worker = InferenceWorker(AsyncSessionLocal, store, runtime, tmp_path / 'jobs', tmp_path / 'classifications')

    def verify_source(label):
        frozen = inventory[label]['file']
        path = Path(frozen['path'])
        actual = file_evidence(path)
        if (actual['sha256'], actual['bytes']) != (frozen['sha256'], frozen['bytes']):
            raise ValueError(f'固定输入与清单不一致：{label}')
        return path, actual

    async def audit_jobs(owner_id):
        async with AsyncSessionLocal() as db:
            rows = await db.execute(select(ClassificationResult, InferenceJob).join(
                InferenceJob, InferenceJob.result_id == ClassificationResult.id,
            ).where(ClassificationResult.user_id == owner_id))
            return [{'year': years[row.image_content_sha256], 'result_id': row.id, 'job_id': job.id,
                     'version_id': job.version_id, 'status': job.status, 'execution_stage': job.execution_stage,
                     'started_at': None if job.started_at is None else job.started_at.isoformat(),
                     'finished_at': None if job.finished_at is None else job.finished_at.isoformat()}
                    for row, job in rows]

    async def consume():
        while True:
            if not await worker.run_once():
                await asyncio.sleep(0.02)

    @asynccontextmanager
    async def lifespan(application):
        try:
            async with original_lifespan(application):
                fixture['loop'] = asyncio.get_running_loop()
                originals = []
                for year in ('2024', '2025'):
                    source, original = verify_source(f'{year}-original')
                    years[original['sha256']] = year
                    originals.append(source)
                    classes, class_info = verify_source(f'{year}-classification')
                    mask, mask_info = verify_source(f'{year}-valid')
                    archive = tmp_path / f'{year}-runner-mask.tif'
                    archived[year] = archive, runner_output(classes, mask, archive)
                    evidence['images'][year] = {'kind': 'whole_original', 'file': original,
                                                 'archived_classes': class_info, 'archived_valid_mask': mask_info,
                                                 'archived_valid_pixels': archived[year][1]}
                owner, _ = await seed_accounts(AsyncSessionLocal, store, 2, tmp_path, tuple(originals))
                fixture['owner'] = owner
                async with AsyncSessionLocal() as db:
                    earlier_path = tmp_path / 'constructed' / '2023-derived.tif'
                    with rasterio.open(originals[0]) as source:
                        edge = min(1024, source.width, source.height)
                        window = Window((source.width - edge) // 2, (source.height - edge) // 2, edge, edge)
                        resolution = source.res[0] * source.crs.linear_units_factor[1]
                    details = construct_earlier(originals[0], earlier_path, window)
                    earlier = Image(user_id=owner['id'], image_name='A2-constructed-2023', image_type='RGB',
                                    resolution=resolution, capture_date=date(2023, 3, 1), satellite='A2 constructed',
                                    img_path=str(earlier_path), bbox=list(transform_bounds(details['crs'], 'EPSG:4326', *details['bounds'])))
                    db.add(earlier)
                    await db.flush()
                    fixture['image_ids'] = [earlier.id, owner['beforeImageId'], owner['afterImageId']]
                    evidence['images']['2023'] = details | {'file': file_evidence(earlier_path),
                                                           'parent_sha256': evidence['images']['2024']['file']['sha256']}
                    years[evidence['images']['2023']['file']['sha256']] = '2023'
                    for year, image_id in zip(('2023', '2024', '2025'), fixture['image_ids'], strict=True):
                        image = await get_image_by_id(db, image_id, owner['id'])
                        evidence['images'][year]['image_id'] = image_id
                        evidence['images'][year]['isolated_file'] = Path(image.img_path).name
                    await db.commit()
                task = asyncio.create_task(consume())
                try:
                    yield
                finally:
                    runtime.release_shared.set()
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
        finally:
            await async_engine.dispose()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app.router, 'lifespan_context', lifespan)
    try:
        with loopback_server(app) as origin:
            owner = fixture['owner']
            evidence['account'] = owner['alias']
            evidence['model_id'] = owner['modelId']
            headers = login(origin, owner['phone'], owner['password'])
            earlier, shared, later = fixture['image_ids']
            first, second = evidence['pairs']
            with httpx.Client(base_url=origin, headers=headers, trust_env=False, timeout=60) as client:
                commands = public_change_commands(client.get('/openapi.json').raise_for_status().json())
                evidence['public_mutating_change_routes'] = commands
                evidence['stop_first_while_shared'] = stop_capability(commands)
                evidence['prepare_2023'] = {}
                prepare_earlier_classification(client, earlier, owner['modelId'], evidence['prepare_2023'])
                try:
                    submit_pair(client, first, earlier, shared, owner['modelId'])
                    assert runtime.entered_shared.wait(60), '2024 作业没有抵达运行中的推理边界'
                    submit_pair(client, second, shared, later, owner['modelId'])
                    deadline = monotonic() + 20
                    while True:
                        a, b = status_pair(client, first), status_pair(client, second)
                        wanted = [(a, 'after', 'CREATED'), (b, 'before', 'WAITING')]
                        if all(point['status'] == 'PROCESSING' and point['periods'][period].get('task_status') == 'RUNNING'
                               and point['periods'][period].get('source') == source for point, period, source in wanted):
                            break
                        assert monotonic() < deadline, '未观察到两个任务在同一个 2024 作业运行时分别等待'
                        sleep(0.2)
                    jobs = asyncio.run_coroutine_threadsafe(audit_jobs(owner['id']), fixture['loop']).result(10)
                    evidence['jobs_while_both_waiting'] = jobs
                    evidence['shared_worker_released_monotonic'] = monotonic()
                finally:
                    runtime.release_shared.set()
                deadline = monotonic() + 240
                while any('result' not in pair for pair in (first, second)):
                    for pair in (first, second):
                        if 'result' not in pair:
                            status_pair(client, pair)
                    assert monotonic() < deadline, '并行任务完成状态超过采集期限'
                    if any('result' not in pair for pair in (first, second)):
                        sleep(2)
                evidence['jobs_after_completion'] = asyncio.run_coroutine_threadsafe(
                    audit_jobs(owner['id']), fixture['loop'],
                ).result(10)
                first_result, second_result = first['result'], second['result']
                assert first_result['periods']['before']['result_id'] == evidence['prepare_2023']['result_id']
                assert first_result['periods']['before']['source'] == 'REUSED'
                shared_jobs = [job for job in evidence['jobs_after_completion'] if job['year'] == '2024']
                pending_shared = [job for job in jobs if job['year'] == '2024']
                assert first_result['inputs']['after_image_id'] == second_result['inputs']['before_image_id'] == shared
                assert len(pending_shared) == len(shared_jobs) == 1
                assert pending_shared[0]['status'] == 'RUNNING' and pending_shared[0]['execution_stage'] == 'INFERENCING'
                assert pending_shared[0]['job_id'] == shared_jobs[0]['job_id']
                assert shared_jobs[0]['status'] == 'SUCCEEDED' and shared_jobs[0]['finished_at'] is not None
                assert first_result['periods']['after']['result_id'] == second_result['periods']['before']['result_id'] == shared_jobs[0]['result_id']
                first_model, second_model = first_result['after']['source']['model'], second_result['before']['source']['model']
                assert first_model['id'] == second_model['id'] == owner['modelId']
                assert first_model['version_id'] == second_model['version_id'] == shared_jobs[0]['version_id']
                assert sum(call['year'] == '2024' for call in runtime.calls) == 1
    finally:
        evidence['container_boundary_invocations'] = runtime.calls
        write_evidence(output, evidence)
