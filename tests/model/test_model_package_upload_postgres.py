"""Upload, immutable asset, lifecycle and concurrency contracts on real PostgreSQL."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from threading import Event

import psycopg2
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from schemas.model.contracts import MLModelUpdateRequest
from services.model.packages import parse_model_package
from services.model.registry import complete_model_validation, receive_model_version
from services.model.storage import LocalModelAssetStore, get_model_asset_store
from tests.support.model_package_fixtures import package_bytes, valid_manifest
from tests.support.postgres import POSTGRES_MARKS
from tests.support.model_catalog import upload
from tests.support.postgres import schema_sessions

pytestmark = POSTGRES_MARKS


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
    assert "还要清理相关任务的临时文件" in response.json()["message"]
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
    assert "仍有记录需要这个模型" in response.json()["detail"]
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
    assert duplicate.json()["detail"] == "版本号已存在，请将 manifest.yml 的 version 改为新版本号后重新打包上传"
    assert len(list(store.root.iterdir())) == 1
    second = upload(client, valid_manifest(version="2.0.0", batch_size=2), model_id=first["model_id"]).json()["data"]
    assert second["version_id"] != first["version_id"]
    user.is_admin = False
    versions = client.get(f'/api/models/{first["model_id"]}/versions').json()["data"]["items"]
    assert [item["version"] for item in versions] == ["2.0.0", "1.0.0"]
    assert all(item["input_description"] == "单幅 GeoTIFF，使用 3 个波段" for item in versions)
    assert not {"sha256", "storage_key", "manifest", "asset_index"}.intersection(versions[0])
    catalog_item = client.get("/api/models/list").json()["data"]["items"][0]
    assert catalog_item["production_version_id"] is None
    for suffix in ("assets", "manifest", "download", f'versions/{first["version_id"]}/assets'):
        assert client.get(f'/api/models/{first["model_id"]}/{suffix}').status_code == 404
    assert upload(client, model_id=first["model_id"]).status_code == 403


def test_trusted_validation_publishes_first_success_without_replacing_production(uploads):
    connection, client, _, _ = uploads
    first = upload(client, model_name="首版本模型").json()["data"]
    second = upload(client, valid_manifest(version="2.0.0"), model_id=first["model_id"]).json()["data"]
    with connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='VALIDATING'")
        cursor.execute("SELECT package_sha256 FROM system_model_versions WHERE id=%s", (first["version_id"],))
        package_hash = cursor.fetchone()[0]
    engine, sessions = schema_sessions(connection)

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

    engine, sessions = schema_sessions(connection)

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
    engine, _ = schema_sessions(connection)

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
