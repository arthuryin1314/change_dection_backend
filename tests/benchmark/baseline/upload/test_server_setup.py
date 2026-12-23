from io import StringIO
import json

from starlette.applications import Starlette
from starlette.testclient import TestClient

from tests.benchmark.baseline.upload.server_setup import observe_uploads
from tests.benchmark.server.events import ServerEvents


def test_direct_transfer_is_single_use_and_preserves_the_original_bytes(tmp_path):
    run_id = '0123456789abcdef0123456789abcdef'
    trace = StringIO()
    events = ServerEvents(run_id, trace)
    app = events.wrap(observe_uploads(Starlette(), tmp_path, events, expected_bytes=6))
    url = '/api/__a2/direct'
    trace_header = {'x-baseline-request': f'{run_id}/u001/direct/1/1'}
    with TestClient(app) as client:
        assert client.post(url, content=b'abcd12').status_code == 404
        assert client.post(url, headers=trace_header, content=b'too short').status_code == 422
        assert client.post(url, headers=trace_header, content=b'abcd12').json() == {'bytes': 6}
        assert client.post(url, headers=trace_header, content=b'other!').status_code == 409

    assert (tmp_path / 'uploads' / 'a2-direct.tif').read_bytes() == b'abcd12'
    written = [row for line in trace.getvalue().splitlines()
               if (row := json.loads(line))['event'] == 'direct_file_received']
    assert [(row['requestId'], row['bytes']) for row in written] == [(trace_header['x-baseline-request'], 6)]
