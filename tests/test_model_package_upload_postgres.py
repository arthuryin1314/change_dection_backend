"""Upload, immutable asset, lifecycle and concurrency contracts on real PostgreSQL."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
import os
from pathlib import Path
from threading import Event

import psycopg2
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy import create_engine
from sqlalchemy.pool import NullPool

from services.model_packages import parse_model_package
from services.model_registry import complete_model_validation, receive_model_version
from schemas.ml_models import MLModelUpdateRequest
from tests.model_package_fixtures import package_bytes, valid_manifest
from utils.model_asset_storage import LocalModelAssetStore, get_model_asset_store

pytest_plugins = ("tests.test_system_model_catalog_postgres",)
pytestmark = pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="需要显式启用隔离 PostgreSQL 集成测试")


@pytest.fixture(params=["migration", "orm"])
def uploads(catalog, tmp_path, request):
    connection, client, user = catalog
    if request.param == "orm":
        from models.Base import Base
        from models.system_models import ModelBuildAttempt, SystemModel, SystemModelVersion
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_schema()")
            schema = cursor.fetchone()[0]
            cursor.execute("DROP TABLE model_build_attempts, system_models, system_model_versions CASCADE")
        engine = create_engine(os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql+psycopg2://", 1), connect_args={"options": f"-csearch_path={schema}"})
        try:
            Base.metadata.create_all(engine, tables=[SystemModel.__table__, SystemModelVersion.__table__, ModelBuildAttempt.__table__])
        finally:
            engine.dispose()
    with connection.cursor() as cursor:
        # The catalog migration fixture has only the fields needed by its legacy
        # migration checks. Give DELETE access to the current reference tables.
        cursor.execute("ALTER TABLE user_info ADD COLUMN username VARCHAR(50), ADD COLUMN phone VARCHAR(20)")
        cursor.execute("ALTER TABLE classification_results ADD COLUMN user_id BIGINT, ADD COLUMN status VARCHAR(16)")
        cursor.execute("ALTER TABLE change_results ADD COLUMN user_id BIGINT, ADD COLUMN status VARCHAR(16), "
                       "ADD COLUMN submitted_inputs JSON")
        cursor.execute(Path("migrations/013_inference_jobs.sql").read_text(encoding="utf-8"))
        cursor.execute(Path("migrations/014_binary_change_tasks.sql").read_text(encoding="utf-8"))
    user.is_admin = True
    store = LocalModelAssetStore(tmp_path / "private")
    client.app.dependency_overrides[get_model_asset_store] = lambda: store
    return connection, client, user, store


def upload(client, manifest=None, **fields):
    return client.post("/api/models/upload", data=fields, files={"file": ("model.zip", package_bytes(manifest), "application/zip")})


def test_delete_removes_all_versions_attempts_and_private_assets_but_keeps_history(uploads):
    connection, client, user, store = uploads
    first = upload(client, model_name="待删除模型").json()["data"]
    upload(client, valid_manifest(version="2.0.0"), model_id=first["model_id"])
    other = upload(client, model_name="保留模型").json()["data"]
    with connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE model_id=%s", ("sha256:" + "c" * 64, first["model_id"]))
        cursor.execute("UPDATE system_models SET production_version_id=%s WHERE id=%s", (first["version_id"], first["model_id"]))
        cursor.execute("INSERT INTO model_build_attempts (version_id, stage, container_name, finished_at) VALUES (%s, 'AVAILABLE', 'completed-test', now())", (first["version_id"],))
        cursor.execute("SELECT source_snapshot FROM classification_results")
        history = cursor.fetchall()
    user.is_admin = False
    assert client.delete(f'/api/models/{first["model_id"]}').status_code == 403
    assert len(list(store.root.iterdir())) == 3
    user.is_admin = True
    response = client.delete(f'/api/models/{first["model_id"]}')
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"cleanup_pending": False}
    assert len(list(store.root.iterdir())) == 1
    assert client.get("/api/models/list").json()["data"]["items"][0]["id"] == other["model_id"]
    assert client.get(f'/api/models/{first["model_id"]}/versions').status_code == 404
    assert client.delete(f'/api/models/{first["model_id"]}').status_code == 404
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM system_model_versions WHERE model_id=%s", (first["model_id"],))
        assert cursor.fetchone() == (0,)
        cursor.execute("SELECT count(*) FROM model_build_attempts")
        assert cursor.fetchone() == (0,)
        cursor.execute("SELECT source_snapshot FROM classification_results")
        assert cursor.fetchall() == history


@pytest.mark.parametrize("status", ["UPLOADING", "BUILDING", "VALIDATING"])
def test_delete_rejects_processing_versions(uploads, status):
    connection, client, _, store = uploads
    item = upload(client, model_name="处理中模型").json()["data"]
    with connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status=%s WHERE id=%s", (status, item["version_id"]))
    assert client.delete(f'/api/models/{item["model_id"]}').status_code == 409
    assert client.get("/api/models/list").json()["data"]["total"] == 1
    assert len(list(store.root.iterdir())) == 1


def test_delete_rejects_unfinished_cleanup_and_referenced_versions_without_losing_assets(uploads):
    connection, client, _, store = uploads
    item = upload(client, model_name="有依赖模型").json()["data"]
    with connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='BUILD_FAILED' WHERE id=%s", (item["version_id"],))
        cursor.execute("INSERT INTO model_build_attempts (version_id, stage, container_name) VALUES (%s, 'FAILED', 'cleanup-pending')", (item["version_id"],))
    response = client.delete(f'/api/models/{item["model_id"]}')
    assert response.status_code == 409
    assert "未清理" in response.json()["message"]
    assert response.json()["data"]["versions"] == [{
        "version_id": item["version_id"], "version": "1.0.0", "accounts": [],
        "system_records": [{"record_type": "build_cleanup_pending", "count": 1}],
    }]
    with connection.cursor() as cursor:
        cursor.execute("UPDATE model_build_attempts SET finished_at=now()")
        # Exercise a real historical FK, including rollback of already deleted
        # build attempts. Future runtime history must use a restrictive FK.
        cursor.execute("CREATE TABLE runtime_history (version_id INTEGER REFERENCES system_model_versions(id) ON DELETE RESTRICT)")
        cursor.execute("INSERT INTO runtime_history VALUES (%s)", (item["version_id"],))
    response = client.delete(f'/api/models/{item["model_id"]}')
    assert response.status_code == 409
    assert "引用" in response.json()["detail"]
    assert len(list(store.root.iterdir())) == 1
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM model_build_attempts")
        assert cursor.fetchone() == (1,)
    assert client.get("/api/models/list").json()["data"]["total"] == 1


def test_delete_reports_asset_cleanup_failure_without_restoring_broken_catalog(uploads, caplog):
    connection, client, _, store = uploads
    item = upload(client, model_name="文件清理异常模型").json()["data"]
    with connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='BUILD_FAILED' WHERE id=%s", (item["version_id"],))

    class UnavailableCleanup:
        def remove(self, key):
            raise OSError("storage unavailable")

    client.app.dependency_overrides[get_model_asset_store] = lambda: UnavailableCleanup()
    response = client.delete(f'/api/models/{item["model_id"]}')
    assert response.status_code == 200
    assert response.json()["data"] == {"cleanup_pending": True}
    assert client.get("/api/models/list").json()["data"]["total"] == 0
    assert len(list(store.root.iterdir())) == 1
    assert "资产待清理" in caplog.text


def test_admin_receives_immutable_versions_and_users_see_only_safe_summaries(uploads):
    _, client, user, store = uploads
    response = upload(client, model_name="测试模型", description="模型说明", tags='["RGB"]')
    assert response.status_code == 200, response.text
    first = response.json()["data"]
    assert first["status"] == "UPLOADING"
    duplicate = upload(client, valid_manifest(batch_size=2), model_id=first["model_id"])
    assert duplicate.status_code == 409
    assert len(list(store.root.iterdir())) == 1
    second = upload(client, valid_manifest(version="2.0.0", batch_size=2), model_id=first["model_id"]).json()["data"]
    assert second["version_id"] != first["version_id"]
    user.is_admin = False
    versions = client.get(f'/api/models/{first["model_id"]}/versions').json()["data"]["items"]
    assert [item["version"] for item in versions] == ["2.0.0", "1.0.0"]
    assert not {"sha256", "storage_key", "manifest", "asset_index"}.intersection(versions[0])
    catalog_item = client.get("/api/models/list").json()["data"]["items"][0]
    assert catalog_item["production_version_id"] is None
    for suffix in ("assets", "manifest", "download", f'versions/{first["version_id"]}/assets'):
        assert client.get(f'/api/models/{first["model_id"]}/{suffix}').status_code == 404
    assert upload(client, model_id=first["model_id"]).status_code == 403


def _sessions(connection):
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_schema()")
        schema = cursor.fetchone()[0]
    engine = create_async_engine(os.environ["DATABASE_URL"], poolclass=NullPool, connect_args={"server_settings": {"search_path": schema}})
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def test_trusted_validation_publishes_first_success_without_replacing_production(uploads):
    connection, client, _, _ = uploads
    first = upload(client, model_name="首版本模型").json()["data"]
    second = upload(client, valid_manifest(version="2.0.0"), model_id=first["model_id"]).json()["data"]
    with connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='VALIDATING'")
        cursor.execute("SELECT package_sha256 FROM system_model_versions WHERE id=%s", (first["version_id"],))
        package_hash = cursor.fetchone()[0]
    engine, sessions = _sessions(connection)

    async def validate():
        try:
            async with sessions() as db:
                with pytest.raises(ValueError):
                    await complete_model_validation(db, first["version_id"], expected_package_sha256="0" * 64, image_digest="sha256:" + "c" * 64)
                await db.rollback()
                await complete_model_validation(db, first["version_id"], expected_package_sha256=package_hash, image_digest="sha256:" + "c" * 64)
            with parse_model_package(BytesIO(package_bytes(valid_manifest(version="2.0.0")))) as package:
                async with sessions() as db:
                    await complete_model_validation(db, second["version_id"], expected_package_sha256=package.package_sha256, image_digest="sha256:" + "d" * 64)
        finally:
            await engine.dispose()

    asyncio.run(validate())
    item = client.get("/api/models/list").json()["data"]["items"][0]
    assert item["production_version_id"] == first["version_id"]
    assert item["version"]["status"] == "AVAILABLE"
    assert client.post(f'/api/models/{first["model_id"]}/versions/{first["version_id"]}/validate', json={"status": "AVAILABLE"}).status_code == 404
    with connection.cursor() as cursor:
        for expression in ("version='changed'", "weight_sha256='changed'", "manifest='{}'", "image_digest='changed'"):
            with pytest.raises(psycopg2.errors.CheckViolation):
                cursor.execute(f"UPDATE system_model_versions SET {expression} WHERE id=%s", (first["version_id"],))


def test_same_model_concurrent_duplicate_is_409_and_leaves_one_new_version(uploads):
    _, client, _, store = uploads
    first = upload(client, model_name="并发模型").json()["data"]
    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _: upload(client, valid_manifest(version="2.0.0"), model_id=first["model_id"]).status_code, range(2)))
    assert sorted(results) == [200, 409]
    assert len(client.get(f'/api/models/{first["model_id"]}/versions').json()["data"]["items"]) == 2
    assert len(list(store.root.iterdir())) == 2


def test_failed_storage_publish_rolls_back_new_model(uploads):
    _, client, _, store = uploads

    class UnavailableStore:
        def put(self, assets):
            raise OSError("storage unavailable")

    client.app.dependency_overrides[get_model_asset_store] = lambda: UnavailableStore()
    with pytest.raises(OSError, match="storage unavailable"):
        upload(client, model_name="未完成模型")
    assert client.get("/api/models/list").json()["data"]["total"] == 0
    assert not store.root.exists()


def test_cancelled_storage_publish_waits_for_thread_then_removes_assets_and_model(uploads):
    connection, client, _, store = uploads
    entered, release = Event(), Event()

    class SlowStore(LocalModelAssetStore):
        def put(self, assets):
            entered.set()
            assert release.wait(5)
            return super().put(assets)

    engine, sessions = _sessions(connection)

    async def interrupted():
        try:
            with parse_model_package(BytesIO(package_bytes())) as package:
                async with sessions() as db:
                    task = asyncio.create_task(receive_model_version(
                        db, package, SlowStore(store.root), model_id=None,
                        metadata=MLModelUpdateRequest(model_name="取消上传模型", description=None, tags=[]),
                    ))
                    assert await asyncio.to_thread(entered.wait, 5)
                    task.cancel()
                    release.set()
                    with pytest.raises(asyncio.CancelledError):
                        await task
        finally:
            release.set()
            await engine.dispose()

    asyncio.run(interrupted())
    assert list(store.root.iterdir()) == []
    assert client.get("/api/models/list").json()["data"]["total"] == 0


def test_asset_migration_is_repeatable_and_assets_reopen_from_opaque_identity(uploads):
    connection, client, _, store = uploads
    accepted = upload(client, model_name="资产模型").json()["data"]
    with connection.cursor() as cursor:
        cursor.execute(Path("migrations/011_model_package_assets.sql").read_text(encoding="utf-8"))
        cursor.execute("SELECT storage_key, asset_index FROM system_model_versions WHERE id=%s", (accepted["version_id"],))
        key, assets = cursor.fetchone()
    weight = next(asset for asset in assets if asset["kind"] == "weight")
    with store.open_asset(key, weight["sha256"]) as source:
        assert source.read() == b"fixture-weight"


def test_framework_display_length_is_validated_before_database_write_and_upload_can_retry(uploads):
    _, client, _, store = uploads
    # Each field fits its manifest limit, but the joined database display value
    # would exceed VARCHAR(100), including its separating space.
    rejected = upload(client, valid_manifest(framework={"name": "n" * 50, "version": "v" * 50}), model_name="框架边界模型")
    assert rejected.status_code == 422, rejected.text
    assert client.get("/api/models/list").json()["data"]["total"] == 0
    assert not store.root.exists()
    accepted = upload(client, valid_manifest(framework={"name": "n" * 50, "version": "v" * 49}), model_name="框架边界模型")
    assert accepted.status_code == 200, accepted.text
    summary = client.get("/api/models/list").json()["data"]["items"][0]["version"]
    assert summary["framework"] == "n" * 50 + " " + "v" * 49


def test_commit_acknowledgement_failure_keeps_assets_of_persisted_version(uploads):
    connection, client, _, store = uploads
    engine, _ = _sessions(connection)

    class LostAcknowledgementSession(AsyncSession):
        async def commit(self):
            await super().commit()
            raise OSError("commit acknowledgement lost")

    sessions = async_sessionmaker(engine, class_=LostAcknowledgementSession, expire_on_commit=False)

    async def interrupted_commit():
        try:
            with parse_model_package(BytesIO(package_bytes())) as package:
                async with sessions() as db:
                    with pytest.raises(OSError, match="commit acknowledgement lost"):
                        await receive_model_version(
                            db, package, store, model_id=None,
                            metadata=MLModelUpdateRequest(model_name="提交已持久化模型", description=None, tags=[]),
                        )
        finally:
            await engine.dispose()

    asyncio.run(interrupted_commit())
    assert client.get("/api/models/list").json()["data"]["total"] == 1
    with connection.cursor() as cursor:
        cursor.execute("SELECT storage_key, asset_index FROM system_model_versions")
        key, assets = cursor.fetchone()
    weight = next(asset for asset in assets if asset["kind"] == "weight")
    with store.open_asset(key, weight["sha256"]) as source:
        assert source.read() == b"fixture-weight"
