"""Version lifecycle observed through HTTP, with a controlled container boundary."""
import asyncio
from pathlib import Path

import pytest
import psycopg2

from tests.support.model_catalog import upload
from tests.support.model_package_fixtures import valid_manifest
from tests.support.postgres import POSTGRES_MARKS, schema_sessions

pytestmark = POSTGRES_MARKS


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

        def validate(self, manifest, image_digest, workspace, name):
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
    stages, cleaned = [], []

    class Containers:
        fail = True

        def prepare(self, manifest, dependency_sha256, pinned_digest):
            stages.append(client.get(path + "/diagnostics").json()["data"]["status"])
            return "sha256:" + "a" * 64, "offline build reused"

        def validate(self, manifest, image_digest, workspace, name):
            stages.append(client.get(path + "/diagnostics").json()["data"]["status"])
            if self.fail:
                raise RuntimeFailure("TIMEOUT", "容器超时", "private stack /internal/model.pth")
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
            identity = failed["identity"]
            user.is_admin = False
            assert client.get(path + "/diagnostics").status_code == 403
            assert client.post(path + "/retry").status_code == 403
            public = client.get(f'/api/models/{first["model_id"]}/versions').json()["data"]
            assert not any(secret in str(public) for secret in ("stack", "sha256", "internal", "logs", "failure"))
            user.is_admin = True
            assert client.post(path + "/retry").status_code == 200
            assert client.post(path + "/retry").status_code == 409
            runtime.fail = False
            assert await worker.run_once()
            success = client.get(path + "/diagnostics").json()["data"]
            assert success["status"] == "AVAILABLE"
            assert success["identity"] == identity
            assert len(success["attempts"]) == 2
            assert success["attempts"][0]["result"] == {"valid_pixels": 62, "inputs": 1}
            item = client.get("/api/models/list").json()["data"]["items"][0]
            assert item["production_version_id"] is None
            assert item["business_capabilities"] == []
            assert client.post(path + "/retry").status_code == 409
            assert not await worker.run_once()
        finally:
            await engine.dispose()

    asyncio.run(process())
    assert stages == ["BUILDING", "VALIDATING", "BUILDING", "VALIDATING"]
    assert len(cleaned) == 2
    assert not list((store.root.parent / "jobs").iterdir())


def test_build_attempt_reference_is_enforced_after_both_initialization_paths(uploads):
    connection, _, _, _ = uploads
    with connection.cursor() as cursor:
        with pytest.raises(psycopg2.errors.ForeignKeyViolation):
            cursor.execute("INSERT INTO model_build_attempts (version_id, stage, container_name) VALUES (-1, 'BUILDING', 'orphan')")


def test_cleanup_failure_blocks_retry_until_worker_recovery(uploads):
    from model_worker.worker import BuildWorker
    from model_worker.runtime import RuntimeFailure

    connection, client, _, store = uploads
    first = upload(client, model_name="恢复清理模型").json()["data"]
    path = f'/api/models/{first["model_id"]}/versions/{first["version_id"]}'

    class Containers:
        unavailable = True

        def prepare(self, *args):
            return "sha256:" + "a" * 64, "reused"

        def validate(self, *args):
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
            assert client.post(path + "/retry").status_code == 409
            assert list(jobs.iterdir())
            with pytest.raises(RuntimeFailure, match="先恢复"):
                await worker.run_once()
            runtime.unavailable = False
            await worker.recover()
            recovered = client.get(path + "/diagnostics").json()["data"]
            assert recovered["attempts"][0]["finished_at"] is not None
            assert not list(jobs.iterdir())
            assert client.post(path + "/retry").status_code == 200
        finally:
            await engine.dispose()

    asyncio.run(process())


@pytest.mark.parametrize("change", ["image", "asset"])
def test_retry_rejects_changed_image_or_asset_without_publishing(uploads, change):
    from model_worker.worker import BuildWorker
    from model_worker.runtime import RuntimeFailure

    connection, client, _, store = uploads
    first = upload(client, model_name="不可变重试").json()["data"]
    path = f'/api/models/{first["model_id"]}/versions/{first["version_id"]}'

    class Containers:
        digest = "sha256:" + "a" * 64

        def prepare(self, *args):
            return self.digest, "environment"

        def validate(self, *args):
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
                next(namespace.iterdir()).write_bytes(b"changed externally")
            await worker.run_once()
            rejected = client.get(path + "/diagnostics").json()["data"]
            assert rejected["status"] == "BUILD_FAILED"
            assert rejected["attempts"][0]["failure"]["code"] == ("IMAGE_CHANGED" if change == "image" else "ASSET_CHANGED")
            assert rejected["identity"] == original["identity"]
            assert rejected["image_digest"] is None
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

        def validate(self, *args):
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
