"""Version lifecycle observed through HTTP, with a controlled container boundary."""
import asyncio
from pathlib import Path

import pytest
import psycopg2

from model_worker.config import WorkerConfig
from model_worker.runtime import DockerRuntime
from tests.support.model_catalog import upload
from tests.support.model_package_fixtures import valid_manifest
from tests.support.postgres import POSTGRES_MARKS, schema_sessions
from tests.support.worker_fixtures import gpu_config

pytestmark = POSTGRES_MARKS


def test_accepted_version_exposes_validation_queue_to_administrators(uploads):
    _, client, _, _ = uploads
    accepted = upload(client, model_name="排队状态模型").json()["data"]
    path = f'/api/models/{accepted["model_id"]}/versions'
    detail = client.get(f'{path}/{accepted["version_id"]}').json()["data"]
    listed = client.get(path).json()["data"]["items"][0]
    progress = detail["validation_progress"]
    assert listed["validation_progress"] == progress
    assert (progress["phase"], progress["state"], progress["attempt_id"]) == ("QUEUED", "WAITING", None)
    assert progress["waiting"]["code"] == "BUILD_QUEUE"
    assert progress["waiting"]["auto_continue"] is True
    assert progress["steps"] == []


def test_sam_rs_validation_failure_is_recorded_and_does_not_block_next_model(uploads):
    from model_worker.runtime import RuntimeFailure
    from model_worker.worker import BuildWorker

    connection, client, _, store = uploads
    sam_manifest = valid_manifest(
        version="1.0.0",
        tile_size=512,
        overlap=128,
        resources={"cpu_cores": 4, "memory_mb": 8192, "gpu_count": 1},
        framework={"name": "pytorch", "version": "2.7.1"},
        cuda="12.8",
    )
    sam = upload(client, sam_manifest, model_name="SAM_RS").json()["data"]
    other = upload(client, valid_manifest(version="1.0.0"), model_name="另一个地物模型").json()["data"]
    engine, sessions = schema_sessions(connection)

    class Runtime:
        def prepare(self, manifest, dependency_sha256, pinned_digest):
            return "sha256:" + "a" * 64, "synthetic environment"

        def validate(self, manifest, image_digest, workspace, name, *, on_output_check_started):
            if manifest.resources.memory_mb == 8192:
                raise RuntimeFailure("SAM_RS_UNAVAILABLE", "SAM_RS 暂不兼容当前运行环境")
            return {"valid_pixels": 62, "inputs": 1}, "synthetic validation passed"

        def cleanup(self, name):
            pass

    async def process():
        try:
            worker = BuildWorker(sessions, store, Runtime(), store.root.parent / "jobs")
            assert await worker.run_once()
            assert await worker.run_once()
        finally:
            await engine.dispose()

    asyncio.run(process())
    sam_status = client.get(f'/api/models/{sam["model_id"]}/versions/{sam["version_id"]}/diagnostics').json()["data"]
    other_status = client.get(f'/api/models/{other["model_id"]}/versions/{other["version_id"]}/diagnostics').json()["data"]
    assert sam_status["status"] == "VALIDATION_FAILED"
    assert sam_status["attempts"][0]["failure"] == {
        "code": "SAM_RS_UNAVAILABLE",
        "message": "SAM_RS 暂不兼容当前运行环境",
    }
    assert other_status["status"] == "AVAILABLE"


def test_failed_validation_can_retry_same_assets_and_publish_with_private_diagnostics(uploads):
    from model_worker.worker import BuildWorker
    from model_worker.runtime import RuntimeFailure

    connection, client, user, store = uploads
    first = upload(client, model_name="Worker 生命周期").json()["data"]
    path = f'/api/models/{first["model_id"]}/versions/{first["version_id"]}'
    stages, progress_phases, cleaned = [], [], []

    def current_progress():
        return client.get(path).json()["data"]["validation_progress"]

    class Containers:
        fail = True

        def prepare(self, manifest, dependency_sha256, pinned_digest):
            stages.append(client.get(path + "/diagnostics").json()["data"]["status"])
            progress_phases.append(current_progress()["phase"])
            return "sha256:" + "a" * 64, "offline build reused"

        def validate(self, manifest, image_digest, workspace, name, *, on_output_check_started):
            stages.append(client.get(path + "/diagnostics").json()["data"]["status"])
            progress_phases.append(current_progress()["phase"])
            if self.fail:
                raise RuntimeFailure("TIMEOUT", "容器超时", "private stack /internal/model.pth")
            on_output_check_started()
            progress_phases.append(current_progress()["phase"])
            return {"valid_pixels": 62, "inputs": 1}, "validation passed"

        def cleanup(self, name):
            cleaned.append(name)

    runtime = Containers()
    engine, sessions = schema_sessions(connection)

    async def process():
        try:
            worker = BuildWorker(sessions, store, runtime, Path(store.root.parent) / "jobs")
            assert await worker.run_once()
            failed = client.get(path + "/diagnostics").json()["data"]
            assert failed["status"] == "VALIDATION_FAILED"
            assert failed["attempts"][0]["failure"]["code"] == "TIMEOUT"
            assert "private stack" in failed["attempts"][0]["logs"]
            progress = current_progress()
            assert (progress["phase"], progress["state"]) == ("TEST_RUNNING", "FAILED")
            assert progress["failure"]["code"] == "TIMEOUT"
            assert "重新验证" in progress["failure"]["next_action"]
            assert "private stack" not in str(progress)
            assert "retry_validation" in client.get(path).json()["data"]["allowed_actions"]
            failed_attempt_id = progress["attempt_id"]
            identity = failed["identity"]
            user.is_admin = False
            assert client.get(path + "/diagnostics").status_code == 403
            assert client.post(path + "/retry").status_code == 403
            public = client.get(f'/api/models/{first["model_id"]}/versions').json()["data"]
            assert not any(secret in str(public) for secret in ("stack", "sha256", "internal", "logs", "failure"))
            user.is_admin = True
            assert client.post(path + "/retry").status_code == 200
            assert client.post(path + "/retry").status_code == 409
            queued = current_progress()
            assert (queued["phase"], queued["attempt_id"], queued["failure"], queued["steps"]) == ("QUEUED", None, None, [])
            runtime.fail = False
            assert await worker.run_once()
            success = client.get(path + "/diagnostics").json()["data"]
            assert success["status"] == "AVAILABLE"
            assert success["identity"] == identity
            assert len(success["attempts"]) == 2
            assert success["attempts"][0]["result"] == {"valid_pixels": 62, "inputs": 1}
            progress = current_progress()
            assert (progress["phase"], progress["state"]) == ("COMPLETED", "COMPLETED")
            assert progress["attempt_id"] != failed_attempt_id
            assert progress["failure"] is None
            assert [(step["phase"], step["state"]) for step in progress["steps"]] == [
                ("PREPARING", "COMPLETED"), ("TEST_RUNNING", "COMPLETED"), ("CHECKING_OUTPUT", "COMPLETED"),
            ]
            assert all(step["elapsed_seconds"] >= 0 and step["finished_at"] for step in progress["steps"])
            item = client.get("/api/models/list").json()["data"]["items"][0]
            assert item["production_version_id"] is None
            assert item["business_capabilities"] == []
            assert client.post(path + "/retry").status_code == 409
            assert not await worker.run_once()
        finally:
            await engine.dispose()

    asyncio.run(process())
    assert stages == ["BUILDING", "VALIDATING", "BUILDING", "VALIDATING"]
    assert progress_phases == ["PREPARING", "TEST_RUNNING", "PREPARING", "TEST_RUNNING", "CHECKING_OUTPUT"]
    assert len(cleaned) == 2
    assert not list((store.root.parent / "jobs").iterdir())


def test_build_attempt_reference_is_enforced_after_both_initialization_paths(uploads):
    connection, _, _, _ = uploads
    with connection.cursor() as cursor:
        with pytest.raises(psycopg2.errors.ForeignKeyViolation):
            cursor.execute("INSERT INTO model_build_attempts (version_id, stage, container_name) VALUES (-1, 'BUILDING', 'orphan')")


class ValidationContainers(DockerRuntime):
    """Control Docker and GPU discovery while retaining the configured resource policy."""

    device = "GPU-validation-progress"
    eligible = False

    def prepare(self, *args):
        return "sha256:" + "a" * 64, "runtime ready"

    def gpu_candidates(self, *args):
        return [self.device] if self.eligible else []

    def validate(self, *args, on_output_check_started):
        on_output_check_started()
        return {"gpu_count": 1}, "validated"

    def cleanup(self, name):
        pass


def test_gpu_request_above_platform_limit_fails_and_next_version_runs(uploads):
    from model_worker.gpu_queue import GpuPool
    from model_worker.worker import BuildWorker

    connection, client, _, store = uploads
    over_limit = valid_manifest(cuda="12.8", resources={"cpu_cores": 2, "memory_mb": 4096, "gpu_count": 2})
    allowed = valid_manifest(cuda="12.8", resources={"cpu_cores": 2, "memory_mb": 4096, "gpu_count": 1})
    first = upload(client, over_limit, model_name="超出 GPU 上限").json()["data"]
    next_model = upload(client, allowed, model_name="一张 GPU 的模型").json()["data"]
    first_path = f'/api/models/{first["model_id"]}/versions/{first["version_id"]}'
    next_path = f'/api/models/{next_model["model_id"]}/versions/{next_model["version_id"]}'
    runtime = ValidationContainers(WorkerConfig.model_validate({**gpu_config(), "max_gpu_count": 1}))
    runtime.eligible = True
    engine, sessions = schema_sessions(connection)

    async def process():
        worker = BuildWorker(sessions, store, runtime, store.root.parent / "jobs", gpu_pool=GpuPool(sessions))
        try:
            assert await asyncio.wait_for(worker.run_once(), timeout=3)
            assert await asyncio.wait_for(worker.run_once(), timeout=3)
        finally:
            await engine.dispose()

    asyncio.run(process())
    failed = client.get(first_path).json()["data"]["validation_progress"]
    assert (failed["phase"], failed["state"], failed["failure"]["code"]) == ("PREPARING", "FAILED", "RESOURCE_POLICY")
    assert "上传新版本" in failed["failure"]["next_action"]
    assert [step["phase"] for step in failed["steps"]] == ["PREPARING"]
    assert client.get(next_path).json()["data"]["validation_progress"]["state"] == "COMPLETED"


def test_validation_waits_for_eligible_and_unoccupied_gpu_then_continues(uploads):
    from model_worker.gpu_queue import GpuPool
    from model_worker.worker import BuildWorker

    connection, client, _, store = uploads
    manifest = valid_manifest(cuda="12.8", resources={"cpu_cores": 2, "memory_mb": 4096, "gpu_count": 1})
    accepted = upload(client, manifest, model_name="GPU 等待模型").json()["data"]
    path = f'/api/models/{accepted["model_id"]}/versions/{accepted["version_id"]}'

    async def wait_for_gpu(code):
        async with asyncio.timeout(6):
            while True:
                progress = client.get(path).json()["data"]["validation_progress"]
                waiting = progress["waiting"]
                if waiting is not None and waiting["code"] == code:
                    assert (progress["phase"], progress["state"], waiting["auto_continue"]) == ("WAITING_GPU", "WAITING", True)
                    return progress
                await asyncio.sleep(0.05)

    runtime = ValidationContainers(WorkerConfig.model_validate(gpu_config()))
    device = runtime.device
    engine, sessions = schema_sessions(connection)

    async def process():
        pool = GpuPool(sessions)
        worker = BuildWorker(sessions, store, runtime, store.root.parent / "jobs", gpu_pool=pool)
        try:
            async with asyncio.TaskGroup() as group:
                async with pool.acquire([device], 1) as devices:
                    assert devices == [device]
                    active = group.create_task(worker.run_once())
                    unavailable = await wait_for_gpu("GPU_REQUIREMENTS")
                    runtime.eligible = True
                    occupied = await wait_for_gpu("GPU_BUSY")
                    assert occupied["steps"][-1]["started_at"] == unavailable["steps"][-1]["started_at"]
                    assert occupied["updated_at"] != unavailable["updated_at"]
                assert await active
        finally:
            await engine.dispose()

    asyncio.run(process())
    progress = client.get(path).json()["data"]["validation_progress"]
    assert progress["state"] == "COMPLETED"
    assert progress["waiting"] is None
    assert [step["phase"] for step in progress["steps"]] == ["PREPARING", "WAITING_GPU", "TEST_RUNNING", "CHECKING_OUTPUT"]


def test_cleanup_failure_blocks_retry_until_worker_recovery(uploads):
    from model_worker.worker import BuildWorker
    from model_worker.runtime import RuntimeFailure

    connection, client, _, store = uploads
    first = upload(client, model_name="恢复清理模型").json()["data"]
    path = f'/api/models/{first["model_id"]}/versions/{first["version_id"]}'
    other = upload(client, model_name="等待清理释放").json()["data"]
    queued_path = f'/api/models/{other["model_id"]}/versions/{other["version_id"]}'

    class Containers:
        unavailable = True

        def prepare(self, *args):
            return "sha256:" + "a" * 64, "reused"

        def validate(self, *args, on_output_check_started):
            raise RuntimeFailure("TIMEOUT", "容器超时")

        def cleanup(self, name):
            if self.unavailable:
                raise RuntimeError("Docker temporarily unavailable")

    runtime = Containers()
    engine, sessions = schema_sessions(connection)
    jobs = store.root.parent / "jobs"

    async def process():
        try:
            worker = BuildWorker(sessions, store, runtime, jobs)
            assert await worker.run_once()
            failed = client.get(path + "/diagnostics").json()["data"]
            assert failed["attempts"][0]["failure"]["code"] == "CLEANUP_FAILED"
            assert failed["attempts"][0]["finished_at"] is None
            assert "retry_validation" not in client.get(path).json()["data"]["allowed_actions"]
            blocked = client.get(queued_path).json()["data"]["validation_progress"]["waiting"]
            assert (blocked["code"], blocked["auto_continue"]) == ("BUILD_CLEANUP_PENDING", False)
            assert client.post(path + "/retry").status_code == 409
            assert list(jobs.iterdir())
            with pytest.raises(RuntimeFailure, match="先恢复"):
                await worker.run_once()
            runtime.unavailable = False
            await worker.recover()
            recovered = client.get(path + "/diagnostics").json()["data"]
            assert recovered["attempts"][0]["finished_at"] is not None
            assert not list(jobs.iterdir())
            assert "retry_validation" in client.get(path).json()["data"]["allowed_actions"]
            waiting = client.get(queued_path).json()["data"]["validation_progress"]["waiting"]
            assert (waiting["code"], waiting["auto_continue"]) == ("BUILD_QUEUE", True)
            assert client.post(path + "/retry").status_code == 200
        finally:
            await engine.dispose()

    asyncio.run(process())


@pytest.mark.parametrize("change,code", [("image", "IMAGE_CHANGED"), ("asset", "ASSET_CHANGED"), ("missing", "ASSET_MISSING")])
def test_retry_rejects_changed_image_or_unavailable_asset_without_publishing(uploads, change, code):
    from hashlib import sha256

    from model_worker.worker import BuildWorker
    from model_worker.runtime import RuntimeFailure

    connection, client, _, store = uploads
    first = upload(client, model_name="不可变重试").json()["data"]
    path = f'/api/models/{first["model_id"]}/versions/{first["version_id"]}'

    class Containers:
        digest = "sha256:" + "a" * 64

        def prepare(self, *args):
            return self.digest, "environment"

        def validate(self, *args, on_output_check_started):
            raise RuntimeFailure("TIMEOUT", "验证超时")

        def cleanup(self, name):
            pass

    runtime = Containers()
    engine, sessions = schema_sessions(connection)

    async def process():
        try:
            worker = BuildWorker(sessions, store, runtime, store.root.parent / "jobs")
            await worker.run_once()
            original = client.get(path + "/diagnostics").json()["data"]
            assert client.post(path + "/retry").status_code == 200
            if change == "image":
                runtime.digest = "sha256:" + "b" * 64
            else:
                namespace = next(store.root.iterdir())
                weights = namespace / sha256(b"fixture-weight").hexdigest()
                if change == "asset":
                    weights.write_bytes(b"changed externally")
                else:
                    weights.unlink()
            await worker.run_once()
            rejected = client.get(path + "/diagnostics").json()["data"]
            assert rejected["status"] == "BUILD_FAILED"
            assert rejected["attempts"][0]["failure"]["code"] == code
            assert rejected["identity"] == original["identity"]
            assert rejected["image_digest"] is None
            progress = client.get(path).json()["data"]["validation_progress"]
            assert (progress["phase"], progress["state"], progress["failure"]["code"]) == ("PREPARING", "FAILED", code)
            if change == "missing":
                assert "weights/model.pth" in progress["failure"]["message"]
                assert "恢复原模型文件" in progress["failure"]["next_action"]
                assert str(store.root) not in str(progress)
        finally:
            await engine.dispose()

    asyncio.run(process())


@pytest.mark.parametrize("failure", ["acknowledgement", "cancellation", "acknowledgement_then_offline"])
def test_committed_success_survives_lost_commit_acknowledgement(uploads, failure):
    from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
    from models.system_models import SystemModelVersion
    from model_worker.worker import BuildWorker

    connection, client, _, store = uploads
    first = upload(client, model_name="发布确认丢失").json()["data"]
    path = f'/api/models/{first["model_id"]}/versions/{first["version_id"]}'
    engine, _ = schema_sessions(connection)

    class Database(AsyncSession):
        async def commit(self):
            publishing = any(isinstance(item, SystemModelVersion) and item.status == "AVAILABLE" for item in self.identity_map.values())
            await super().commit()
            if publishing:
                if failure == "cancellation":
                    raise asyncio.CancelledError
                if failure == "acknowledgement_then_offline":
                    assert client.post(path + "/offline").status_code == 200
                raise OSError("COMMIT acknowledgement lost")

    class Containers:
        def prepare(self, *args):
            return "sha256:" + "a" * 64, "reused"

        def validate(self, *args, on_output_check_started):
            return {"valid_pixels": 62}, "passed"

        def cleanup(self, name):
            pass

    async def process():
        try:
            worker = BuildWorker(async_sessionmaker(engine, class_=Database, expire_on_commit=False), store, Containers(), store.root.parent / "jobs")
            if failure == "cancellation":
                with pytest.raises(asyncio.CancelledError):
                    await worker.run_once()
            else:
                assert await worker.run_once()
            result = client.get(path + "/diagnostics").json()["data"]
            assert result["status"] == ("OFFLINE" if failure == "acknowledgement_then_offline" else "AVAILABLE")
            assert result["attempts"][0]["stage"] == "AVAILABLE"
            assert result["attempts"][0]["failure"] is None
            assert result["attempts"][0]["result"] == {"valid_pixels": 62}
            assert client.get("/api/models/list").json()["data"]["items"][0]["production_version_id"] is None
        finally:
            await engine.dispose()

    asyncio.run(process())
