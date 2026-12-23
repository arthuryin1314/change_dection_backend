"""Verify one 2024 classification is reused across two synthetic A2 year pairs."""

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import date
import os
from pathlib import Path
from secrets import token_hex
from time import monotonic, sleep
from uuid import uuid4

import httpx
import pytest

from tests.benchmark.imagery import file_evidence, write_evidence
from tests.benchmark.performance_baseline import loopback_server, login


def submit_pair(client, before, after, model):
    request_id = str(uuid4())
    path = '/api/change-results'
    response = client.post(path, json={'request_id': request_id, 'before_image_id': before, 'after_image_id': after,
                                       'model_id': model})
    accepted = response.status_code
    response.raise_for_status()
    started = monotonic()
    attempts = []
    while monotonic() - started < 30:
        status = client.get(f'{path}/{request_id}')
        result = status.json()['data']
        attempts.append({'http_status': status.status_code, 'status': result['status'], 'phase': result['phase'],
                         'elapsed_seconds': monotonic() - started})
        if status.status_code == 200:
            return {'request_id': request_id, 'accepted_http_status': accepted, 'status_checks': attempts, 'result': result}
        status.raise_for_status()
        sleep(0.05)
    raise RuntimeError(f'构造三期采集超时（{request_id}）')


@pytest.mark.postgres
@pytest.mark.usefixtures('isolated_postgres')
def test_same_owner_and_model_reuses_middle_year_through_http(monkeypatch, tmp_path):
    output = Path(os.environ['A2_IMAGERY_SHARED_OUTPUT']).resolve()
    for key, directory in (('CHANGE_RESULT_ARTIFACT_DIR', 'artifacts'), ('CLASSIFICATION_RESULT_DIR', 'classifications'),
                           ('CHANGE_INPUT_SNAPSHOT_DIR', 'snapshots'), ('MODEL_ASSET_DIR', 'models')):
        monkeypatch.setenv(key, str(tmp_path / directory))
    for key, value in (('PYTHON_DOTENV_DISABLED', '1'), ('SQL_ECHO', 'false'), ('JWT_SECRET_KEY', token_hex(32)),
                       ('JWT_ALGORITHM', 'HS256'), ('JWT_ACCESS_TOKEN_EXPIRE_HOURS', '1'),
                       ('GEOSERVER_URL', 'http://127.0.0.1:1/geoserver'), ('GEOSERVER_WORKSPACE', 'a2-disposable')):
        monkeypatch.setenv(key, value)

    from config.db_config import AsyncSessionLocal, async_engine
    from crud.image.records import get_image_by_id
    from inference_worker.worker import InferenceWorker
    from main import app
    from models.images import Image
    from services.model.storage import get_model_asset_store
    from tests.benchmark.server.fixtures import SyntheticContainer, _write_image, seed_accounts

    fixture = {}
    original_lifespan = app.router.lifespan_context
    store = get_model_asset_store()
    worker = InferenceWorker(AsyncSessionLocal, store, SyntheticContainer(), tmp_path / 'jobs', tmp_path / 'classifications')

    async def consume():
        while True:
            if not await worker.run_once():
                await asyncio.sleep(0.02)

    @asynccontextmanager
    async def lifespan(application):
        try:
            async with original_lifespan(application):
                owner, _ = await seed_accounts(AsyncSessionLocal, store, 2, tmp_path)
                account_id = owner['id']
                async with AsyncSessionLocal() as db:
                    input_path = tmp_path / 'constructed' / '2023.tif'
                    bbox = _write_image(input_path, 1, -1)
                    earlier = Image(user_id=account_id, image_name='A2-constructed-2023', image_type='RGB', resolution=0.8,
                                    capture_date=date(2023, 3, 1), satellite='constructed', img_path=str(input_path), bbox=bbox)
                    db.add(earlier)
                    await db.flush()
                    fixture['image_ids'] = [earlier.id, owner['beforeImageId'], owner['afterImageId']]
                    fixture['files'] = []
                    for image_id in fixture['image_ids']:
                        image = await get_image_by_id(db, image_id, account_id)
                        fixture['files'].append(file_evidence(Path(image.img_path)))
                    await db.commit()
                fixture['owner'] = owner
                task = asyncio.create_task(consume())
                try:
                    yield
                finally:
                    task.cancel()
                    with suppress(asyncio.CancelledError):
                        await task
        finally:
            await async_engine.dispose()

    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(app.router, 'lifespan_context', lifespan)
    with loopback_server(app) as origin:
        owner = fixture['owner']
        headers = login(origin, owner['phone'], owner['password'])
        earlier, shared, later = fixture['image_ids']
        with httpx.Client(base_url=origin, headers=headers, trust_env=False, timeout=60) as client:
            first = submit_pair(client, earlier, shared, owner['modelId'])
            second = submit_pair(client, shared, later, owner['modelId'])
    write_evidence(output, {'source': 'constructed-2023-2024-2025', 'inference': 'A1 synthetic container boundary',
                            'account': owner['alias'], 'images': dict(zip(('2023', '2024', '2025'), fixture['files'])),
                            'pairs': [first, second]})
    first_result, second_result = first['result'], second['result']
    assert first_result['inputs']['after_image_id'] == second_result['inputs']['before_image_id'] == shared
    assert first_result['periods']['after']['result_id'] == second_result['periods']['before']['result_id']
    assert first_result['periods']['after']['source'] == 'CREATED'
    assert second_result['periods']['before']['source'] == 'REUSED'
    first_model, second_model = first_result['after']['source']['model'], second_result['before']['source']['model']
    assert first_model['id'] == second_model['id'] == owner['modelId']
    assert first_model['version_id'] == second_model['version_id']
