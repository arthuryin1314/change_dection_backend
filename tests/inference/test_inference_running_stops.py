"""Exercise running inference stops and GPU order at the Docker boundary."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from subprocess import CompletedProcess
from threading import Event

import pytest

from inference_worker import worker as inference_worker
from model_worker import runtime as docker_runtime
from model_worker.config import WorkerConfig
from model_worker.gpu_queue import GpuPool
from model_worker.heartbeat import worker_heartbeat
from model_worker.runtime import DockerRuntime, RuntimeFailure
from model_worker.worker import BuildWorker
from tests.support.inference import register, submit, worker
from tests.support.postgres import POSTGRES_MARKS
from tests.support.worker_cli import ControlledDocker
from tests.support.worker_fixtures import gpu_config, gpu_package


pytestmark = POSTGRES_MARKS


@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_stopping_keeps_the_gpu_until_a_restarted_worker_confirms_cleanup(inference_env, monkeypatch):
    env = inference_env
    result_id = submit(env, register(env))
    (first,) = env.client.get("/api/tasks").json()["data"]["items"]
    next_result_id = submit(env, register(env))
    stop_path = f"/api/tasks/{first['id']}/stop"
    polling, resume = Event(), Event()

    class Docker(ControlledDocker):
        allow_removal = False
        starts = 0

        def __call__(self, arguments, **kwargs):
            if arguments[1] == "inspect" and self.starts == 1 and not polling.is_set():
                polling.set()
                assert resume.wait(10), "未收到继续轮询的信号"
            if arguments[1:3] == ["rm", "--force"] and not self.allow_removal:
                raise RuntimeFailure("ENGINE_ERROR", "Docker 正暂时不可用")
            completed = super().__call__(arguments, **kwargs)
            if arguments[1] == "start":
                self.starts += 1
                if self.starts == 1:
                    self.states[arguments[2]].update(Status="running", Running=True)
                    (self.containers[arguments[2]]["/output"] / "mask.tif").write_bytes(b"unfinished")
            return completed

    docker = Docker("success")
    monkeypatch.setattr(docker_runtime, "_command", docker)
    config = WorkerConfig.model_validate(gpu_config() | {"timeout_seconds": 5})

    def task_status():
        tasks = env.client.get("/api/tasks").json()["data"]["items"]
        return next(task["status"] for task in tasks if task["id"] == first["id"])

    original = worker(env, DockerRuntime(config))
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(asyncio.run, original.run_once())
        try:
            assert polling.wait(10), "推理未启动"
            stopped = env.client.post(stop_path, json={"expected_attempt_no": 1})
            assert stopped.status_code == 200, stopped.text
            assert task_status() == "STOPPING"
            assert env.client.get("/api/notifications").json()["data"]["items"] == []
        finally:
            resume.set()
        assert running.result(timeout=10)

    restarted = worker(env, DockerRuntime(config))
    assert not asyncio.run(restarted.run_once())
    assert docker.starts == 1
    assert task_status() == "STOPPING"
    assert docker.containers
    assert not (env.root / "results" / result_id).exists()

    docker.allow_removal = True
    asyncio.run(restarted.recover())
    assert task_status() == "STOPPED"
    assert not docker.containers
    assert not list((env.root / "jobs").iterdir())
    (message,) = env.client.get("/api/notifications").json()["data"]["items"]
    assert message["outcome"] == "stopped"
    assert asyncio.run(restarted.run_once())
    assert docker.starts == 2
    assert env.client.get(f"/api/identification-results/{next_result_id}").json()["data"]["status"] == "SUCCEEDED"


@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_stop_wins_against_raster_preparation_without_blocking_the_request(inference_env, monkeypatch):
    env = inference_env
    result_id = submit(env, register(env))
    (task,) = env.client.get("/api/tasks").json()["data"]["items"]
    # Exercise the path length of a nested application artifact volume on Windows.
    storage = env.root / "classifications" / ("volume-" + "x" * 36)
    docker = ControlledDocker("success")
    monkeypatch.setattr(docker_runtime, "_command", docker)
    runtime = DockerRuntime(WorkerConfig.model_validate(gpu_config()))
    running = inference_worker.InferenceWorker(env.sessions, env.store, runtime, env.root / "jobs", storage)
    staged, release = Event(), Event()
    summarize = inference_worker.summarize_classification_area_m2

    def held_area(classes, mask):
        assert classes.is_file() and mask.is_file()
        assert not (storage / result_id).exists()
        staged.set()
        assert release.wait(10), "未收到继续读取栅格的信号"
        return summarize(classes, mask)

    monkeypatch.setattr(inference_worker, "summarize_classification_area_m2", held_area)
    with ThreadPoolExecutor(max_workers=2) as pool:
        processing = pool.submit(asyncio.run, running.run_once())
        try:
            assert staged.wait(10), "未观察到完整的预备栅格"
            stopping = pool.submit(env.client.post, f"/api/tasks/{task['id']}/stop", json={"expected_attempt_no": 1})
            response = stopping.result(5)
            assert response.status_code == 200, response.text
            assert env.client.get("/api/notifications").json()["data"]["items"] == []
        finally:
            release.set()
        assert processing.result(10)
    (message,) = env.client.get("/api/notifications").json()["data"]["items"]
    assert message["outcome"] == "stopped"
    assert not (storage / result_id).exists()
    assert not list(storage.glob("*.stage*"))


@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
@pytest.mark.parametrize("inference_first", [True, False])
def test_single_inference_worker_and_validation_share_the_gpu_in_acceptance_order(
    inference_env, monkeypatch, inference_first,
):
    env = inference_env
    production = register(env)
    first_result_id = submit(env, production)
    next_production = register(env)
    active, release = Event(), Event()

    class Docker(ControlledDocker):
        starts: list[str] = []

        def __call__(self, arguments, **kwargs):
            if arguments[1] == "inspect" and len(self.starts) == 1 and not active.is_set():
                active.set()
                assert release.wait(10), "未收到第一个容器的退出信号"
            completed = super().__call__(arguments, **kwargs)
            if arguments[1] == "start":
                self.starts.append("inference" if arguments[2].startswith("rs-infer-") else "validation")
            return completed

    def queue_both():
        def queue_validation():
            response = env.client.post("/api/models/upload", data={"model_name": "同时等待的验证"},
                                       files={"file": ("model.zip", gpu_package("success"), "application/zip")})
            assert response.status_code == 200, response.text

        if inference_first:
            submit(env, next_production)
            queue_validation()
        else:
            queue_validation()
            submit(env, next_production)

    docker = Docker("success")
    monkeypatch.setattr(docker_runtime, "_command", docker)
    config = WorkerConfig.model_validate(gpu_config())
    inference = worker(env, DockerRuntime(config))
    validation_runtime = DockerRuntime(config)
    validation = BuildWorker(env.sessions, env.store, validation_runtime, env.root / "builds", gpu_pool=GpuPool(env.sessions))

    async def run():
        async with worker_heartbeat(env.sessions, "test-validation", runtime=validation_runtime, kind="validation"):
            initial = await asyncio.to_thread(env.client.get, f"/api/identification-results/{first_result_id}")
            assert initial.json()["data"]["wait_reason"] == "WORKER_OFFLINE"
            async with (
                worker_heartbeat(env.sessions, inference.worker_id, runtime=inference.runtime),
                worker_heartbeat(env.sessions, "standby-inference", runtime=inference.runtime),
            ):
                processing = asyncio.create_task(inference.run_once())
                try:
                    assert await asyncio.to_thread(active.wait, 10), "未观察到第一个容器占卡"
                    await asyncio.to_thread(queue_both)
                    validating = asyncio.create_task(validation.run_once())
                    for _ in range(100):
                        if list((env.root / "builds").iterdir()):
                            break
                        await asyncio.sleep(0.02)
                    assert docker.starts == ["inference"]
                finally:
                    release.set()
                assert await processing
                for _ in range(100):
                    if await inference.run_once():
                        break
                    await asyncio.sleep(0.03)
                assert await asyncio.wait_for(validating, 10)

    asyncio.run(run())
    other = ["inference", "validation"] if inference_first else ["validation", "inference"]
    assert docker.starts == ["inference", *other]


@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
@pytest.mark.parametrize("other_architectures", [["sm_86"], ["sm_80"]], ids=["same-device", "no-device"])
def test_ambiguous_validation_environment_does_not_reserve_the_gpu(inference_env, monkeypatch, other_architectures):
    env = inference_env
    production = register(env)
    response = env.client.post("/api/models/upload", data={"model_name": "匹配多个验证环境"},
                               files={"file": ("model.zip", gpu_package("success"), "application/zip")})
    assert response.status_code == 200, response.text
    result_id = submit(env, production)

    monkeypatch.setattr(docker_runtime, "_command", ControlledDocker("success"))
    config = gpu_config()
    inference = worker(env, DockerRuntime(WorkerConfig.model_validate(config)))
    approval = config["profiles"][0]
    config["profiles"].append({**approval, "id": "also-approved", "architectures": other_architectures})
    validation = DockerRuntime(WorkerConfig.model_validate(config))

    async def run():
        async with worker_heartbeat(env.sessions, "ambiguous-validation", runtime=validation, kind="validation"):
            assert await inference.run_once()

    asyncio.run(run())
    result = env.client.get(f"/api/identification-results/{result_id}").json()["data"]
    assert result["status"] == "SUCCEEDED"


@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_validation_retry_has_priority_when_its_pinned_image_selects_one_environment(inference_env, monkeypatch):
    env = inference_env
    production = register(env)
    response = env.client.post("/api/models/upload", data={"model_name": "固定镜像的重新验证"},
                               files={"file": ("model.zip", gpu_package("success"), "application/zip")})
    assert response.status_code == 200, response.text
    model = response.json()["data"]

    class Docker(ControlledDocker):
        reject_validation = True

        def __call__(self, arguments, **kwargs):
            result = super().__call__(arguments, **kwargs)
            if arguments[1] == "start" and arguments[2].startswith("rs-build-") and self.reject_validation:
                self.states[arguments[2]]["ExitCode"] = 7
            return result

    docker = Docker("success")
    monkeypatch.setattr(docker_runtime, "_command", docker)
    config = gpu_config()
    approved = WorkerConfig.model_validate(config)
    builds_root = env.root / "builds"
    first = BuildWorker(env.sessions, env.store, DockerRuntime(approved), builds_root)
    assert asyncio.run(first.run_once())
    retry = env.client.post(f'/api/models/{model["model_id"]}/versions/{model["version_id"]}/retry')
    assert retry.status_code == 200, retry.text
    result_id = submit(env, production)

    docker.reject_validation = False
    approval = config["profiles"][0]
    config["profiles"].append({**approval, "id": "other-image", "image_digest": "sha256:" + "a" * 64})
    validation = DockerRuntime(WorkerConfig.model_validate(config))
    retried = BuildWorker(env.sessions, env.store, validation, builds_root, gpu_pool=GpuPool(env.sessions))
    inference = worker(env, DockerRuntime(approved))

    async def run():
        async with worker_heartbeat(env.sessions, "validation-retry", runtime=validation, kind="validation"):
            assert not await inference.run_once()
            assert await retried.run_once()
            assert await inference.run_once()

    asyncio.run(run())
    result = env.client.get(f"/api/identification-results/{result_id}").json()["data"]
    assert result["status"] == "SUCCEEDED"
