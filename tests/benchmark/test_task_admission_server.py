import asyncio
from collections import Counter
from contextlib import asynccontextmanager
import sys
from types import SimpleNamespace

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
