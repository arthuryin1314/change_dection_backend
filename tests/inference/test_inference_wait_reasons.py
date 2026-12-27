"""Read inference wait reasons through the business progress endpoints."""

from time import monotonic, sleep

from tests.support.binary_change import TASKS, pair, submit as submit_binary
from tests.support.inference import register, run_standalone_cli, start_standalone_cli, submit
from tests.support.postgres import POSTGRES_MARKS
from tests.support.worker_fixtures import gpu_config


pytestmark = POSTGRES_MARKS


def _worker_heartbeat(cursor):
    cursor.execute("SELECT heartbeat_at FROM inference_worker_status WHERE NOT stopped")
    heartbeat, = cursor.fetchone()
    return heartbeat


def _wait_for_next_heartbeat(cursor, after, process):
    deadline = monotonic() + 6
    while _worker_heartbeat(cursor) <= after:
        assert process.poll() is None, process.communicate()
        if monotonic() >= deadline:
            process.kill()
            raise AssertionError(("the worker did not refresh its heartbeat", process.communicate()))
        sleep(.05)


def test_identification_progress_reports_worker_not_started(inference_env):
    env = inference_env
    accepted = env.client.post("/api/identification-results", json={
        "image_id": env.image_id, "model_id": register(env)["model_id"],
    })
    assert accepted.status_code == 202, accepted.text
    submission = accepted.json()["data"]

    response = env.client.get(f'/api/identification-results/{submission["result_id"]}')

    assert response.status_code == 200
    progress = response.json()["data"]
    assert progress["task_status"] == "QUEUED"
    assert progress["wait_reason"] == "WORKER_OFFLINE"
    assert submission["wait_reason"] == progress["wait_reason"]


def test_binary_progress_reports_worker_not_started(inference_env):
    env = inference_env
    task = submit_binary(env, {**pair(env), "model_id": register(env, paired=True)["model_id"]})

    response = env.client.get(f'{TASKS}/{task["task_id"]}')

    assert response.status_code == 200
    progress = response.json()["data"]
    assert progress["status"] == "QUEUED"
    assert progress["wait_reason"] == "WORKER_OFFLINE"
    assert task["wait_reason"] == progress["wait_reason"]


def test_idle_worker_heartbeat_distinguishes_queue_and_process_loss(inference_env):
    env = inference_env
    result_id = submit(env, register(env))
    url = f"/api/identification-results/{result_id}"

    def reason():
        response = env.client.get(url)
        assert response.status_code == 200, response.text
        progress = response.json()["data"]
        assert progress["task_status"] == "QUEUED"
        return progress["wait_reason"]

    with env.connection, env.connection.cursor() as cursor:
        # Leave the existing job queued so separate Worker processes can be started and killed.
        cursor.execute("SELECT id FROM inference_jobs WHERE result_id=%s FOR UPDATE", (result_id,))
        with start_standalone_cli(env, gpu_config(), controlled_docker="success") as process:
            deadline = monotonic() + 5
            while reason() != "QUEUED":
                assert process.poll() is None, process.communicate()
                assert monotonic() < deadline, "the standalone worker never became available"
                sleep(.05)
            heartbeat = _worker_heartbeat(cursor)
            cursor.execute(
                "SELECT pg_terminate_backend(pid) FROM pg_stat_activity "
                "WHERE datname=current_database() AND application_name=current_schema() || '-cli'"
            )
            assert any(terminated for terminated, in cursor.fetchall())
            _wait_for_next_heartbeat(cursor, heartbeat, process)
            assert process.poll() is None and reason() == "QUEUED"
            other = run_standalone_cli(env, gpu_config(), "--once", controlled_docker="success")
            assert other.returncode == 0, other.stderr
            assert reason() == "QUEUED"

        cursor.execute(
            "UPDATE inference_worker_status SET heartbeat_at=clock_timestamp() - INTERVAL '11 seconds' "
            "WHERE NOT stopped"
        )
    assert reason() == "WORKER_UNRESPONSIVE"

    with env.connection, env.connection.cursor() as cursor:
        cursor.execute("SELECT id FROM inference_jobs WHERE result_id=%s FOR UPDATE", (result_id,))
        replacement = run_standalone_cli(env, gpu_config(), "--once", controlled_docker="success")
        assert replacement.returncode == 0, replacement.stderr
    assert reason() == "WORKER_OFFLINE"


def test_heartbeat_is_refreshed_during_a_blocking_inference(inference_env, monkeypatch):
    env = inference_env
    active_id = submit(env, register(env))
    monkeypatch.setenv("CLI_TEST_PAUSE_CONTAINER_START", str(env.root))

    with start_standalone_cli(env, gpu_config(), "--once", controlled_docker="success") as process:
        deadline = monotonic() + 8
        while not (env.root / "entered").exists():
            assert process.poll() is None, process.communicate()
            assert monotonic() < deadline, "the standalone worker never reached its container"
            sleep(.05)

        queued_id = submit(env, register(env))
        with env.connection.cursor() as cursor:
            _wait_for_next_heartbeat(cursor, _worker_heartbeat(cursor), process)

        progress = env.client.get(f"/api/identification-results/{queued_id}").json()["data"]
        assert (progress["task_status"], progress["wait_reason"]) == ("QUEUED", "QUEUED")
        active = env.client.get(f"/api/identification-results/{active_id}").json()["data"]
        assert active["task_status"] == "RUNNING" and "wait_reason" not in active

        (env.root / "release").touch()
        stdout, stderr = process.communicate(timeout=20)
        assert process.returncode == 0, stdout + stderr

    active = env.client.get(f"/api/identification-results/{active_id}").json()["data"]
    assert active["task_status"] == "SUCCEEDED" and "wait_reason" not in active
