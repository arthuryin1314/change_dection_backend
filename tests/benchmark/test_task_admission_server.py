import asyncio
from collections import Counter
from contextlib import asynccontextmanager
from datetime import datetime, timezone
import json
import sys
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock

import pytest

from tests.benchmark import task_admission_server


@pytest.mark.parametrize(('count', 'expected'), [
    (3, {'identification': 1, 'classification': 1, 'binary': 1}),
    (158, {'identification': 64, 'classification': 47, 'binary': 47}),
])
def test_admission_fixture_uses_the_required_business_mix(count, expected):
    assert Counter(task_admission_server.account_kinds(count)) == expected


def test_admission_server_rejects_other_account_counts_before_connecting(monkeypatch, capsys):
    monkeypatch.setattr(sys, 'argv', ['task-admission-server', 'serve', '--directory', '.tmp/g2-bad-count',
                                     '--accounts', '4'])
    with pytest.raises(SystemExit) as failure:
        task_admission_server.main()
    assert failure.value.code == 2
    assert '--accounts' in capsys.readouterr().err


@pytest.fixture
def audit_round(tmp_path, monkeypatch):
    monkeypatch.setattr(task_admission_server.server, 'ROOT', tmp_path)
    monkeypatch.setenv('DATABASE_URL', 'postgresql+asyncpg://offline:offline@127.0.0.1/development')
    directory = tmp_path / '.tmp' / 'audit'
    directory.mkdir(parents=True)
    run_id = 'b' * 32
    state = {'runId': run_id, 'database': 'torch_free_check_' + run_id}
    fixture = {'runId': run_id, 'inferenceBoundary': 'formal-model-queue-only'}
    for name, data in [('state', state), ('fixture', fixture)]:
        (directory / f'{name}.json').write_text(json.dumps(data), encoding='utf-8')
    monkeypatch.setattr(sys, 'argv', ['task-admission-server', 'audit', '--directory', str(directory)])
    connect = Mock(side_effect=AssertionError('audit must not make a real connection'))
    monkeypatch.setattr(task_admission_server.server, '_connect', connect)
    return directory, state, fixture, connect


def test_admission_audit_exports_one_read_only_snapshot_of_the_matching_round(audit_round):
    directory, state, _, connect = audit_round
    database = MagicMock()
    cursor = database.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = state['database'], state['runId']
    cursor.description = [('started_at',)]
    cursor.fetchall.side_effect = [[], [], [(datetime(2027, 1, 1, tzinfo=timezone.utc),)], [], []]
    connect.side_effect = None
    connect.return_value = database

    task_admission_server.main()

    target, = connect.call_args.args
    assert (target.host, target.port, target.database) == ('127.0.0.1', 5432, state['database'])
    connect.assert_called_once()
    assert database.method_calls[0][0] == 'set_session'
    assert database.method_calls[0].kwargs == {'readonly': True, 'isolation_level': 'REPEATABLE READ'}
    assert 'current_database()' in cursor.execute.call_args_list[0].args[0]
    assert all(call.args[0].lstrip().upper().startswith('SELECT ') for call in cursor.execute.call_args_list)
    database.commit.assert_not_called()
    database.close.assert_called_once()
    assert json.loads((directory / 'ledger.json').read_text(encoding='utf-8')) == {
        'runId': state['runId'], 'receipts': [], 'comparisons': [],
        'tasks': [{'started_at': '2027-01-01 00:00:00+00:00'}], 'jobs': [], 'notices': [],
    }


@pytest.mark.parametrize(('source', 'changes', 'message'), [
    ('state', {'database': 'development'}, '本轮隔离库'),
    ('state', {'runId': '../development'}, '运行号'),
    ('fixture', {'runId': 'c' * 32}, '本轮 G2'),
    ('fixture', {'inferenceBoundary': 'synthetic-container'}, '本轮 G2'),
])
def test_admission_audit_rejects_unrelated_run_before_connecting(audit_round, capsys, source, changes, message):
    directory, state, fixture, connect = audit_round
    original = state if source == 'state' else fixture
    (directory / f'{source}.json').write_text(json.dumps(original | changes), encoding='utf-8')

    with pytest.raises(SystemExit) as failure:
        task_admission_server.main()

    assert failure.value.code == 2
    assert message in capsys.readouterr().err
    connect.assert_not_called()
    assert not (directory / 'ledger.json').exists()


def test_admission_audit_rejects_directory_outside_scratch(audit_round, monkeypatch, capsys):
    directory, _, _, connect = audit_round
    outside = directory.parent.parent / 'outside'
    directory.rename(outside)
    monkeypatch.setattr(sys, 'argv', ['task-admission-server', 'audit', '--directory', str(outside)])

    with pytest.raises(SystemExit) as failure:
        task_admission_server.main()

    assert failure.value.code == 2
    assert '.tmp' in capsys.readouterr().err
    connect.assert_not_called()
    assert not (outside / 'ledger.json').exists()


def test_admission_audit_requires_database_run_marker_before_reading_tasks(audit_round, capsys):
    directory, state, _, connect = audit_round
    database = MagicMock()
    cursor = database.cursor.return_value.__enter__.return_value
    cursor.fetchone.return_value = state['database'], 'c' * 32
    connect.side_effect = None
    connect.return_value = database

    with pytest.raises(SystemExit) as failure:
        task_admission_server.main()

    assert failure.value.code == 2
    assert '隔离建库标记' in capsys.readouterr().err
    assert 'current_database()' in cursor.execute.call_args.args[0]
    cursor.execute.assert_called_once()
    assert not (directory / 'ledger.json').exists()


@pytest.mark.parametrize('gpu', [False, True])
def test_whole_image_worker_requires_explicit_gpu_option(monkeypatch, gpu):
    arguments = ['task-admission-server', 'serve', '--directory', '.tmp/g2-whole', '--scenario', 'whole']
    monkeypatch.setattr(sys, 'argv', [*arguments, *(['--gpu'] if gpu else [])])

    def run(parser, args, *, fixture):
        assert args.scenario == 'whole'
        assert fixture.worker_active is gpu
        assert fixture.inference_boundary == ('real-docker-gpu' if gpu else 'formal-model-queue-only')

    monkeypatch.setattr(task_admission_server.server, 'run', run)
    task_admission_server.main()


@pytest.mark.parametrize('command', ['halt', 'stop'])
def test_worker_finishes_its_current_job_before_quitting(tmp_path, monkeypatch, command):
    from model_worker import heartbeat

    outcomes = []

    @asynccontextmanager
    async def record_worker_exit(*args, **kwargs):
        yield
        outcomes.append('worker-exited')

    async def run_once():
        (tmp_path / command).touch()
        await asyncio.sleep(0)
        outcomes.append('job-finished')
        return True

    monkeypatch.setattr(heartbeat, 'worker_heartbeat', record_worker_exit)
    worker = SimpleNamespace(worker_id='test-g2', runtime=None, run_once=run_once)
    asyncio.run(task_admission_server.work(None, worker, tmp_path))
    assert outcomes == ['job-finished', 'worker-exited']
    assert (tmp_path / 'halted').is_file()
