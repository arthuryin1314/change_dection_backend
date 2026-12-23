import asyncio
import json

from fastapi import FastAPI
from fastapi.testclient import TestClient
import httpx

from tests.benchmark.server.events import ServerEvents


def test_tagged_response_is_correlated_and_clock_is_available_only_on_the_wrapped_app(tmp_path):
    app = FastAPI()

    @app.get('/images')
    def images():
        return {'images': []}

    run_id = '0123456789abcdef0123456789abcdef'
    output = tmp_path / 'server.jsonl'
    key = f'{run_id}/u001/login/1/2'
    with output.open('x', encoding='utf-8') as stream:
        events = ServerEvents(run_id, stream)
        with TestClient(events.wrap(app)) as client:
            clock = client.get('/api/__a1/clock').json()
            assert clock['runId'] == run_id
            assert clock['serverSentEpochMs'] >= clock['serverReceivedEpochMs']
            assert client.get('/images', headers={'x-baseline-request': key}).json() == {'images': []}
            client.get('/images', headers={'x-baseline-request': key.replace(run_id, 'previous-run')})

    with TestClient(app) as client:
        assert client.get('/api/__a1/clock').status_code == 404
    records = [json.loads(line) for line in output.read_text(encoding='utf-8').splitlines()]
    assert [record['event'] for record in records] == ['request_received', 'response_started', 'response_sent']
    assert all(record['requestId'] == key and record['account'] == 'u001' for record in records)
    assert records[-1]['httpStatus'] == 200
    assert records[0]['serverMonotonicNs'] <= records[-1]['serverMonotonicNs']


def test_concurrent_request_contexts_remain_separate_when_one_handler_fails(tmp_path):
    run_id = '0123456789abcdef0123456789abcdef'
    output = tmp_path / 'server.jsonl'
    app = FastAPI()

    async def exercise(events):
        barrier = asyncio.Barrier(2)

        @app.get('/work/{job}')
        async def work(job):
            await barrier.wait()
            events.emit('job_observed', kind='internal_job', jobId=job)
            if job == 'failed-job':
                raise RuntimeError('failure after the requests overlap')
            return {'jobId': job}

        transport = httpx.ASGITransport(app=events.wrap(app), raise_app_exceptions=False)
        async with httpx.AsyncClient(transport=transport, base_url='http://testserver') as client:
            async def call(account, job):
                response = await client.get(f'/work/{job}', headers={
                    'x-baseline-request': f'{run_id}/{account}/submit/1/1',
                })
                events.emit('context_leaked')
                return response.status_code

            assert await asyncio.gather(call('u001', 'good-job'), call('u002', 'failed-job')) == [200, 500]

    with output.open('x', encoding='utf-8') as stream:
        asyncio.run(exercise(ServerEvents(run_id, stream)))

    rows = [json.loads(line) for line in output.read_text(encoding='utf-8').splitlines()]
    assert {row['jobId']: row['account'] for row in rows if row['event'] == 'job_observed'} == {
        'good-job': 'u001', 'failed-job': 'u002',
    }
    assert [row['account'] for row in rows if row['event'] == 'request_interrupted'] == ['u002']
    assert {row['account']: row['httpStatus'] for row in rows if row['event'] == 'response_sent'} == {
        'u001': 200, 'u002': 500,
    }
    assert all(row['event'] != 'context_leaked' for row in rows)


def test_disabled_details_leave_only_the_isolation_clock(tmp_path):
    run_id = '0123456789abcdef0123456789abcdef'
    output = tmp_path / 'server.jsonl'
    app = FastAPI()

    @app.get('/images')
    def images():
        events.emit('account_lookup_finished')
        return {'images': []}

    with output.open('x', encoding='utf-8') as stream:
        events = ServerEvents(run_id, stream, detailed=False)
        with TestClient(events.wrap(app)) as client:
            key = f'{run_id}/u001/login/1/2'
            clock = client.get('/api/__a1/clock').json()
            assert (clock['runId'], clock['detailedTiming']) == (run_id, False)
            assert client.get('/images', headers={'x-baseline-request': key}).json() == {'images': []}

    assert output.read_text(encoding='utf-8') == ''
