"""Resume the original business inference through a controlled Docker boundary."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
import json
from subprocess import CompletedProcess
from threading import Event
from uuid import uuid4

import pytest
import rasterio
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from inference_worker.worker import InferenceWorker
from model_worker import runtime as docker_runtime
from model_worker.config import WorkerConfig
from model_worker.gpu_queue import gpu_lock_key
from model_worker.runtime import DockerRuntime
from models.inference_jobs import InferenceJob
from tests.support.binary_change import TASKS, pair
from tests.support.binary_change import submit as submit_binary
from tests.support.inference import register, submit, worker
from tests.support.postgres import POSTGRES_MARKS
from tests.support.worker_cli import ControlledDocker
from tests.support.worker_fixtures import GPU_IMAGE, gpu_config


pytestmark = POSTGRES_MARKS


@pytest.mark.parametrize("engine_reply", ["running", "unreachable", "other-owner"])
def test_recovery_keeps_original_container_and_gpu_until_it_can_confirm_the_outcome(inference_env, monkeypatch, engine_reply):
    env = inference_env
    result_id = submit(env, register(env))
    name = "rs-infer-" + uuid4().hex
    workspace = env.root / "jobs" / name
    (workspace / "output").mkdir(parents=True)
    partial = workspace / "output" / ".partial-mask.tif"
    partial.write_bytes(b"still-writing")
    with env.connection.cursor() as cursor:
        cursor.execute(
            "UPDATE inference_jobs SET status='RUNNING', execution_stage='INFERENCING', container_name=%s, "
            "worker_id=%s, gpu_devices='[\"GPU-fixture-0\"]' WHERE result_id=%s",
            (name, uuid4().hex, result_id),
        )

    def docker(arguments, **kwargs):
        if arguments[1:] == ["info", "--format", "{{.ID}}"]:
            return CompletedProcess(arguments, 0, "fixture-docker-engine", "")
        assert arguments[1:] == ["container", "inspect", name], arguments
        if engine_reply == "unreachable":
            return CompletedProcess(arguments, 1, "", "Cannot connect to the Docker daemon")
        mounts = [
            {"Source": str(workspace / folder), "Destination": "/" + folder, "Type": "bind", "RW": folder == "output"}
            for folder in ("input", "output", "model", "runtime")
        ]
        document = {
            "Id": "1" * 64,
            "Name": "/" + name,
            "Image": GPU_IMAGE if engine_reply == "running" else "sha256:" + "0" * 64,
            "Config": {"Labels": {"rs.model-inference": "true"}},
            "Mounts": mounts,
            "HostConfig": {"DeviceRequests": [{"DeviceIDs": ["GPU-fixture-0"]}]},
            "State": {"Status": "running", "Running": True},
        }
        return CompletedProcess(arguments, 0, json.dumps([document]), "")

    monkeypatch.setattr(docker_runtime, "_command", docker)
    asyncio.run(worker(env, DockerRuntime(WorkerConfig.model_validate(gpu_config()))).recover())

    with env.connection.cursor() as cursor:
        cursor.execute("SELECT status, execution_stage, container_name, gpu_devices, finished_at "
                       "FROM inference_jobs WHERE result_id=%s", (result_id,))
        stage = "INFERENCING" if engine_reply == "running" else "RECOVERING"
        assert cursor.fetchone() == ("RUNNING", stage, name, ["GPU-fixture-0"], None)
    assert partial.read_bytes() == b"still-writing"


class WorkerStopped(BaseException):
    """Simulate a process exit at an external boundary, before cleanup can run."""


def test_binary_recovery_keeps_published_history_during_a_later_execution(inference_env, monkeypatch):
    env = inference_env
    model = register(env, paired=True)
    result_id = submit_binary(env, {**pair(env), "model_id": model["model_id"]})["task_id"]

    class Docker(ControlledDocker):
        starts = 0

        def __call__(self, arguments, **kwargs):
            completed = super().__call__(arguments, **kwargs)
            if arguments[1] == "start":
                self.starts += 1
                if self.starts == 2:
                    # A different valid output must leave the saved labels and statistics intact.
                    with rasterio.open(self.containers[arguments[2]]["/output"] / "mask.tif", "r+") as raster:
                        pixels = raster.read(1)
                        pixels[pixels == 1] = 0
                        raster.write(pixels, 1)
                    raise WorkerStopped
            return completed

    docker = Docker("success")
    monkeypatch.setattr(docker_runtime, "_command", docker)
    config = WorkerConfig.model_validate(gpu_config())
    original = worker(env, DockerRuntime(config))
    assert asyncio.run(original.run_once())

    progress_url = f"{TASKS}/{result_id}"
    result_url = f"{progress_url}/result"
    history_url = "/api/change-results/history/unified?mode=binary"
    initial_history = env.client.get(history_url).json()["data"]["items"]
    assert [(item["result_id"], bool(item["completed_at"])) for item in initial_history] == [(result_id, True)]
    initial = env.client.get(result_url).json()["data"]
    raster = env.client.get(initial["raster_url"]).content
    (message,) = env.client.get("/api/notifications").json()["data"]["items"]
    assert message["outcome"] == "success"

    # A later internal execution keeps the published result; it has no new user operation.
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE inference_jobs SET status='QUEUED', started_at=NULL, finished_at=NULL "
                       "WHERE binary_result_id=%s", (result_id,))
    with pytest.raises(WorkerStopped):
        asyncio.run(original.run_once())

    def assert_preserved():
        assert env.client.get(history_url).json()["data"]["items"] == initial_history
        saved = env.client.get(result_url).json()["data"]
        for field in ("changed_pixels", "changed_area_m2", "valid_area_m2", "change_ratio", "raster_url", "preview_url"):
            assert saved[field] == initial[field]
        assert env.client.get(saved["raster_url"]).content == raster
        assert env.client.get("/api/notifications").json()["data"]["items"] == [message]

    assert env.client.get(progress_url).json()["data"]["status"] == "RUNNING"
    assert_preserved()
    restarted = worker(env, DockerRuntime(config))
    asyncio.run(restarted.recover())
    finished = env.client.get(progress_url).json()["data"]
    assert (finished["status"], bool(finished["finished_at"])) == ("SUCCEEDED", True)
    assert docker.starts == 2
    assert not docker.containers
    assert_preserved()


@pytest.mark.parametrize("binary", [False, True], ids=["classification", "binary"])
@pytest.mark.parametrize("point", [
    "before-start", "writing-raster", "legacy-exited", "before-publication", "before-commit", "conflicting-publication",
])
def test_original_job_resumes_only_the_missing_work(inference_env, monkeypatch, binary, point):
    env = inference_env
    model = register(env, paired=binary)
    if binary:
        request = {**pair(env), "model_id": model["model_id"]}
        result_id = submit_binary(env, request)["task_id"]
        progress = f"{TASKS}/{result_id}"
        root = env.binary_root
        filenames = ("binary.tif",)
    else:
        result_id = submit(env, model)
        progress = f"/api/identification-results/{result_id}"
        root = env.root / "results"
        filenames = ("classes.tif", "valid_mask.tif")
    paths = [root / result_id / filename for filename in filenames]
    reference = "binary_result_id" if binary else "result_id"
    operation_type = "binary_change" if binary else "identification"
    with env.connection.cursor() as cursor:
        cursor.execute(f"SELECT id FROM inference_jobs WHERE {reference}=%s", (result_id,))
        job_id = cursor.fetchone()[0]
    inspecting, allow_inspection = Event(), Event()

    class Docker(ControlledDocker):
        def __init__(self):
            super().__init__("success")
            self.starts = []

        def __call__(self, arguments, **kwargs):
            if point == "before-start" and arguments[1:3] == ["container", "inspect"] and not inspecting.is_set():
                inspecting.set()
                assert allow_inspection.wait(10), "未收到恢复核对的继续信号"
            if arguments[1] == "start":
                name = arguments[2]
                self.starts.append(name)
                if len(self.starts) == 1 and point == "before-start":
                    raise WorkerStopped
                if len(self.starts) == 1 and point == "writing-raster":
                    self.states[name].update(Status="exited", ExitCode=143)
                    (self.containers[name]["/output"] / "mask.tif").write_bytes(b"partial TIFF")
                    raise WorkerStopped
            completed = super().__call__(arguments, **kwargs)
            if arguments[1] == "start" and point == "legacy-exited":
                raise WorkerStopped
            if arguments[1:3] == ["rm", "--force"] and point in ("before-publication", "conflicting-publication"):
                raise WorkerStopped
            return completed

    class Database(AsyncSession):
        async def commit(self):
            if point == "before-commit" and any(
                isinstance(row, InferenceJob) and row.status == "SUCCEEDED" for row in self.identity_map.values()
            ):
                assert all(path.is_file() for path in paths)
                raise WorkerStopped
            await super().commit()

    docker = Docker()
    monkeypatch.setattr(docker_runtime, "_command", docker)
    config = WorkerConfig.model_validate(gpu_config())
    original_sessions = async_sessionmaker(env.sessions.kw["bind"], class_=Database, expire_on_commit=False)
    original = InferenceWorker(original_sessions, env.store, DockerRuntime(config), env.root / "jobs", env.root / "results")
    with pytest.raises(WorkerStopped):
        asyncio.run(original.run_once())
    if point == "legacy-exited":
        with env.connection.cursor() as cursor:
            cursor.execute("UPDATE inference_jobs SET runtime_identity=NULL WHERE id=%s", (job_id,))
    assert env.client.get(progress).json()["data"]["status"] != "SUCCEEDED"
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM operation_notifications WHERE operation_type=%s", (operation_type,))
        assert cursor.fetchone() == (0,)
    unaffected = root / uuid4().hex
    unaffected.mkdir(parents=True)
    (unaffected / "previous.tif").write_bytes(b"existing result")
    existing = [(path.stat().st_mtime_ns, path.read_bytes()) for path in paths] if point == "before-commit" else None

    restarted = worker(env, DockerRuntime(config))
    if point == "conflicting-publication":
        paths[0].parent.mkdir(parents=True)
        paths[0].write_bytes(b"unrelated existing result")
        assert not asyncio.run(restarted.run_once())
        assert paths[0].read_bytes() == b"unrelated existing result"
        with env.connection.cursor() as cursor:
            cursor.execute("SELECT status, execution_stage, finished_at FROM inference_jobs WHERE id=%s", (job_id,))
            assert cursor.fetchone() == ("RUNNING", "RECOVERING", None)
        paths[0].unlink()
        paths[0].parent.rmdir()
    if point == "before-start":
        with ThreadPoolExecutor(max_workers=1) as pool:
            recovering = pool.submit(asyncio.run, restarted.run_once())
            try:
                assert inspecting.wait(10), "恢复未核对 Docker 容器"
                retry_id = submit_binary(env, request)["task_id"] if binary else submit(env, model)
                assert retry_id == result_id
            finally:
                allow_inspection.set()
            assert recovering.result(timeout=10)
    else:
        asyncio.run(restarted.run_once())
    assert env.client.get(progress).json()["data"]["status"] == "SUCCEEDED"
    assert all(path.is_file() for path in paths)
    if existing is not None:
        assert [(path.stat().st_mtime_ns, path.read_bytes()) for path in paths] == existing
    assert len(docker.starts) == (2 if point in ("before-start", "writing-raster") else 1)
    with env.connection.cursor() as cursor:
        cursor.execute(f"SELECT id, status, finished_at IS NOT NULL FROM inference_jobs WHERE {reference}=%s", (result_id,))
        assert cursor.fetchall() == [(job_id, "SUCCEEDED", True)]
        cursor.execute("SELECT outcome FROM operation_notifications WHERE operation_type=%s", (operation_type,))
        assert cursor.fetchall() == [("success",)]
    assert (unaffected / "previous.tif").read_bytes() == b"existing result"
    assert not list((env.root / "jobs").iterdir())
    assert not docker.containers


def test_late_recovery_cannot_replace_the_new_attempt_progress_after_its_lock_connection_is_lost(
    inference_env, monkeypatch,
):
    env = inference_env
    result_id = submit(env, register(env))
    config = WorkerConfig.model_validate(gpu_config())
    monkeypatch.setattr(docker_runtime, "_command", ControlledDocker("success"))

    class BeforeCommit(AsyncSession):
        async def commit(self):
            if any(isinstance(row, InferenceJob) and row.status == "SUCCEEDED" for row in self.identity_map.values()):
                raise WorkerStopped
            await super().commit()

    sessions = async_sessionmaker(env.sessions.kw["bind"], class_=BeforeCommit, expire_on_commit=False)
    original = InferenceWorker(sessions, env.store, DockerRuntime(config), env.root / "jobs", env.root / "results")
    with pytest.raises(WorkerStopped):
        asyncio.run(original.run_once())
    final = env.root / "results" / result_id / "classes.tif"
    final.write_bytes(b"publication now conflicts")

    rolled_back, allow_reread = Event(), Event()

    class AfterRollback(AsyncSession):
        async def rollback(self):
            await super().rollback()
            rolled_back.set()
            assert await asyncio.to_thread(allow_reread.wait, 10), "未收到继续核对信号"

    sessions = async_sessionmaker(env.sessions.kw["bind"], class_=AfterRollback, expire_on_commit=False)
    stale = InferenceWorker(sessions, env.store, DockerRuntime(config), env.root / "jobs", env.root / "results")
    owner, container = uuid4().hex, "rs-infer-" + uuid4().hex
    with ThreadPoolExecutor(max_workers=1) as pool:
        recovery = pool.submit(asyncio.run, stale.recover())
        try:
            assert rolled_back.wait(10), "尚未进入恢复发布后的数据库回滚"
            with env.connection.cursor() as cursor:
                cursor.execute("SELECT id FROM inference_jobs WHERE result_id=%s", (result_id,))
                job_id = cursor.fetchone()[0]
                key = gpu_lock_key("job:" + job_id)
                cursor.execute(
                    """
                    SELECT pg_terminate_backend(pid, 5000) FROM pg_locks
                     WHERE locktype='advisory' AND granted AND objsubid=1
                       AND database=(SELECT oid FROM pg_database WHERE datname=current_database())
                       AND classid::bigint=%s AND objid::bigint=%s
                    """,
                    ((key >> 32) & 0xFFFFFFFF, key & 0xFFFFFFFF),
                )
                assert cursor.fetchall() == [(True,)]
                # A new connection has claimed a replacement execution while the old Worker is paused.
                cursor.execute(
                    "UPDATE inference_jobs SET worker_id=%s, container_name=%s, execution_stage='INFERENCING' WHERE id=%s",
                    (owner, container, job_id),
                )
        finally:
            allow_reread.set()
        with pytest.raises(DBAPIError):
            recovery.result(timeout=10)

    with env.connection.cursor() as cursor:
        cursor.execute("SELECT worker_id, container_name, execution_stage FROM inference_jobs WHERE id=%s", (job_id,))
        assert cursor.fetchone() == (owner, container, "INFERENCING")
    assert final.read_bytes() == b"publication now conflicts"
