"""Upload, immutable asset, lifecycle and concurrency contracts on real PostgreSQL."""
import asyncio
from concurrent.futures import ThreadPoolExecutor
from io import BytesIO
from pathlib import Path
from threading import Barrier, Event
from uuid import uuid4

import psycopg2
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from schemas.model.contracts import MLModelUpdateRequest
from services.model.packages import parse_model_package
from services.model.lifecycle import complete_model_validation
from services.model.registry import receive_model_version
from services.model.storage import LocalModelAssetStore, get_model_asset_store
from tests.support.model_package_fixtures import package_bytes, valid_manifest
from tests.support.postgres import POSTGRES_MARKS
from tests.support.model_catalog import upload
from tests.support.postgres import schema_sessions

pytestmark = POSTGRES_MARKS


@pytest.mark.parametrize("append", [False, True])
def test_lost_upload_response_is_recovered_and_replayed_by_submission(uploads, append):
    connection, client, _, store = uploads
    submission_id = str(uuid4())
    fields = {"submission_id": submission_id, "model_name": "需核对的模型"}
    manifest = valid_manifest()
    if append:
        model = upload(client, model_name="需核对的模型").json()["data"]
        fields = {"submission_id": submission_id, "model_id": model["model_id"]}
        manifest = valid_manifest(version="2.0.0")
    receipt_url = f"/api/models/uploads/{submission_id}"
    assert client.get(receipt_url).status_code == 404

    # Discard the successful POST response and only recover via the original ID.
    assert upload(client, manifest, **fields).status_code == 200
    result = client.get(receipt_url)
    assert result.status_code == 200, result.text
    receipt = result.json()["data"]
    assert receipt["submission_id"] == submission_id
    assert receipt["version"] == manifest["version"]
    assert receipt["status"] == "UPLOADING"
    assert client.post(receipt_url + "/resolve").json()["data"] == receipt
    assert upload(client, manifest, **fields).json()["data"] == receipt
    assert client.get("/api/models/list").json()["data"]["total"] == 1
    versions = client.get(f'/api/models/{receipt["model_id"]}/versions').json()["data"]["items"]
    assert len(versions) == len(list(store.root.iterdir())) == 1 + append
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM model_validation_operations WHERE version_id=%s", (receipt["version_id"],))
        assert cursor.fetchone() == (1,)


def test_final_check_closes_unaccepted_submission_while_assets_are_being_copied(uploads):
    connection, client, _, store = uploads
    entered, release = Event(), Event()

    class SlowStore(LocalModelAssetStore):
        def put(self, assets):
            entered.set()
            assert release.wait(5)
            return super().put(assets)

    client.app.dependency_overrides[get_model_asset_store] = lambda: SlowStore(store.root)
    submission_id = str(uuid4())
    receipt_url = f"/api/models/uploads/{submission_id}"
    expected = {"submission_id": submission_id, "status": "NOT_ACCEPTED"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        inflight = pool.submit(upload, client, submission_id=submission_id, model_name="尚未受理的模型")
        try:
            assert entered.wait(5)
            assert client.get(receipt_url).status_code == 404
            response = client.post(receipt_url + "/resolve")
            assert response.status_code == 200, response.text
            assert response.json()["data"] == expected
        finally:
            release.set()
        late = inflight.result(timeout=5)
    assert late.status_code == 410, late.text
    assert late.json()["data"]["error_code"] == "MODEL_UPLOAD_SUBMISSION_NOT_ACCEPTED"
    assert client.get(receipt_url).status_code == 410
    assert client.post(receipt_url + "/resolve").json()["data"] == expected
    assert client.get("/api/models/list").json()["data"]["total"] == 0
    assert list(store.root.iterdir()) == []
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM model_validation_operations")
        assert cursor.fetchone() == (0,)


def test_concurrent_same_submission_creates_one_version_and_validation_operation(uploads):
    connection, client, user, store = uploads
    copying = Barrier(2, timeout=5)
    cleaning, release = Event(), Event()

    class ConcurrentStore(LocalModelAssetStore):
        def put(self, assets):
            copying.wait()
            return super().put(assets)

        def remove(self, key):
            cleaning.set()
            assert release.wait(5)
            super().remove(key)

    client.app.dependency_overrides[get_model_asset_store] = lambda: ConcurrentStore(store.root)
    submission_id = str(uuid4())
    with ThreadPoolExecutor(max_workers=2) as pool:
        requests = [
            pool.submit(upload, client, submission_id=submission_id, model_name="并发上传模型")
            for _ in range(2)
        ]
        try:
            assert cleaning.wait(5)
            with connection.cursor() as cursor:
                cursor.execute("SELECT id FROM user_info WHERE id=%s FOR UPDATE NOWAIT", (user.id,))
                assert cursor.fetchone() == (user.id,)
        finally:
            release.set()
        responses = [request.result(timeout=5) for request in requests]
    assert all(response.status_code == 200 for response in responses)
    receipt = responses[0].json()["data"]
    assert responses[1].json()["data"] == receipt
    assert client.get("/api/models/list").json()["data"]["total"] == 1
    assert len(list(store.root.iterdir())) == 1
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM model_validation_operations")
        assert cursor.fetchone() == (1,)


def test_upload_submission_conflicts_cannot_replace_the_original_version(uploads):
    _, client, _, store = uploads
    submission_id = str(uuid4())
    fields = {"submission_id": submission_id, "model_name": "原模型资料"}
    receipt = upload(client, **fields).json()["data"]
    for manifest, conflicting_fields in [
        (valid_manifest(batch_size=2), fields),
        (valid_manifest(), {**fields, "model_name": "已修改模型资料"}),
        (valid_manifest(), {"submission_id": submission_id, "model_id": receipt["model_id"]}),
    ]:
        response = upload(client, manifest, **conflicting_fields)
        assert response.status_code == 409, response.text
        assert response.json()["data"]["error_code"] == "MODEL_UPLOAD_SUBMISSION_CONFLICT"
    extra_attempt = upload(client, valid_manifest(batch_size=2), submission_id=str(uuid4()), model_id=receipt["model_id"])
    assert extra_attempt.status_code == 409, extra_attempt.text
    assert "版本号已存在" in extra_attempt.json()["detail"]
    assert client.get(f"/api/models/uploads/{submission_id}").json()["data"] == receipt
    assert len(list(store.root.iterdir())) == 1


def test_upload_receipts_are_private_and_removed_on_account_deletion(uploads):
    connection, client, user, _ = uploads
    submission_id = str(uuid4())
    receipt = upload(client, submission_id=submission_id, model_name="共享模型").json()["data"]
    receipt_url = f"/api/models/uploads/{submission_id}"
    user.is_admin = False
    assert client.get(receipt_url).status_code == 403
    assert client.post(receipt_url + "/resolve").status_code == 403

    user.id, user.is_admin = 2, True
    with connection.cursor() as cursor:
        cursor.execute("UPDATE user_info SET is_admin=true WHERE id=2")
    assert client.get(receipt_url).status_code == 404
    assert client.post(receipt_url + "/resolve").json()["data"]["status"] == "NOT_ACCEPTED"

    user.id = 1
    assert client.get(receipt_url).json()["data"] == receipt
    with connection.cursor() as cursor:
        cursor.execute("DELETE FROM user_info WHERE id=1")
        cursor.execute("SELECT initiator_id FROM model_upload_submissions")
        assert cursor.fetchall() == [(2,)]
        cursor.execute("SELECT initiator_id FROM model_validation_operations")
        assert cursor.fetchall() == [(None,)]
    user.id = 2
    assert client.get(f'/api/models/{receipt["model_id"]}/versions/{receipt["version_id"]}').status_code == 200
    assert client.post(receipt_url + "/resolve").json()["data"]["status"] == "NOT_ACCEPTED"


def test_deleting_model_leaves_submission_closed_to_replay(uploads):
    connection, client, _, store = uploads
    submission_id = str(uuid4())
    fields = {"submission_id": submission_id, "model_name": "待删除的已受理模型"}
    receipt = upload(client, **fields).json()["data"]
    with connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='BUILD_FAILED' WHERE id=%s", (receipt["version_id"],))
    receipt_url = f"/api/models/uploads/{submission_id}"
    assert client.get(receipt_url).json()["data"]["status"] == "BUILD_FAILED"
    assert client.delete(f'/api/models/{receipt["model_id"]}').status_code == 200
    for response in [client.get(receipt_url), client.post(receipt_url + "/resolve"), upload(client, **fields)]:
        assert response.status_code == 410, response.text
        assert response.json()["data"]["error_code"] == "MODEL_UPLOAD_SUBMISSION_DELETED"
    assert client.get("/api/models/list").json()["data"]["total"] == 0
    assert list(store.root.iterdir()) == []


def test_upload_submission_migration_preserves_existing_receipts_and_guards_rollback(uploads):
    connection, client, _, _ = uploads
    migration = Path("migrations/035_model_upload_submissions.sql").read_text(encoding="utf-8")
    rollback = Path("migrations/rollback/035_model_upload_submissions.sql").read_text(encoding="utf-8")
    with connection.cursor() as cursor:
        cursor.execute(rollback)
        cursor.execute(rollback)
        cursor.execute(migration)
    submission_id = str(uuid4())
    receipt = upload(client, submission_id=submission_id, model_name="应保留回执的模型").json()["data"]
    with connection.cursor() as cursor:
        cursor.execute(migration)
        with pytest.raises(psycopg2.errors.RaiseException, match="存在模型包提交记录"):
            cursor.execute(rollback)
        cursor.execute("ROLLBACK")
    assert client.get(f"/api/models/uploads/{submission_id}").json()["data"] == receipt


def test_invalid_numbered_upload_leaves_no_version_or_validation_operation(uploads):
    connection, client, _, store = uploads
    submission_id = str(uuid4())
    response = client.post(
        "/api/models/upload",
        data={"submission_id": submission_id, "model_name": "无效模型包"},
        files={"file": ("model.zip", b"not a ZIP", "application/zip")},
    )
    assert response.status_code == 422, response.text
    assert response.json()["data"]["error_code"] == "MODEL_PACKAGE_INVALID"
    assert client.get(f"/api/models/uploads/{submission_id}").status_code == 404
    assert client.get("/api/models/list").json()["data"]["total"] == 0
    assert not store.root.exists()
    with connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM model_validation_operations")
        assert cursor.fetchone() == (0,)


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
    versions_url = f'/api/models/{first["model_id"]}/versions'
    versions = client.get(versions_url).json()["data"]["items"]
    assert [item["version"] for item in versions] == ["2.0.0", "1.0.0"]
    assert all(item["input_description"] == "单幅 GeoTIFF，使用 3 个波段" for item in versions)
    assert not {"sha256", "storage_key", "manifest", "asset_index"}.intersection(versions[0])
    user.is_admin = False
    assert client.get(versions_url).json()["data"] == {"production_version_id": None, "items": []}
    catalog_item = client.get("/api/models/list").json()["data"]["items"][0]
    assert catalog_item["production_version_id"] is None
    assert catalog_item["version"] is None
    for suffix in ("assets", "manifest", "download", f'versions/{first["version_id"]}/assets'):
        assert client.get(f'/api/models/{first["model_id"]}/{suffix}').status_code == 404
    assert upload(client, model_id=first["model_id"]).status_code == 403


def test_trusted_validation_keeps_versions_inactive_even_if_current_version_is_offlined(uploads):
    connection, client, _, _ = uploads
    first = upload(client, model_name="首版本模型").json()["data"]
    second = upload(client, valid_manifest(version="2.0.0"), model_id=first["model_id"]).json()["data"]
    third = upload(client, valid_manifest(version="3.0.0"), model_id=first["model_id"]).json()["data"]
    base = f'/api/models/{first["model_id"]}/versions'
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
            assert client.get(base).json()["data"]["production_version_id"] is None
            assert client.post(f'{base}/{first["version_id"]}/production').status_code == 200
            with parse_model_package(BytesIO(package_bytes(valid_manifest(version="2.0.0")))) as package:
                async with sessions() as db:
                    await complete_model_validation(db, second["version_id"], expected_package_sha256=package.package_sha256, image_digest="sha256:" + "d" * 64)
            assert client.get(base).json()["data"]["production_version_id"] == first["version_id"]
            assert client.post(f'{base}/{first["version_id"]}/offline').status_code == 200
            with parse_model_package(BytesIO(package_bytes(valid_manifest(version="3.0.0")))) as package:
                async with sessions() as db:
                    await complete_model_validation(db, third["version_id"], expected_package_sha256=package.package_sha256, image_digest="sha256:" + "e" * 64)
        finally:
            await engine.dispose()

    asyncio.run(validate())
    item = client.get("/api/models/list").json()["data"]["items"][0]
    assert item["production_version_id"] is None
    assert item["version"]["status"] == "AVAILABLE"
    assert client.post(f'/api/models/{first["model_id"]}/versions/{first["version_id"]}/validate', json={"status": "AVAILABLE"}).status_code == 404
    with connection.cursor() as cursor:
        for expression in ("version='changed'", "weight_sha256='changed'", "manifest='{}'", "image_digest='changed'"):
            with pytest.raises(psycopg2.errors.CheckViolation):
                cursor.execute(f"UPDATE system_model_versions SET {expression} WHERE id=%s", (first["version_id"],))


def test_admin_manually_enables_offlines_and_restores_versions(uploads):
    connection, client, user, _ = uploads
    first = upload(client, model_name="手动启用模型").json()["data"]
    second = upload(client, valid_manifest(version="2.0.0"), model_id=first["model_id"]).json()["data"]
    base = f'/api/models/{first["model_id"]}/versions'
    first_url, second_url = (f'{base}/{item["version_id"]}' for item in (first, second))
    assert client.post(first_url + "/production").status_code == 409
    with connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s", ("sha256:" + "c" * 64,))

    assert client.post(first_url + "/production").json()["data"] == {"production_version_id": first["version_id"]}
    assert client.post(first_url + "/offline").json()["data"] == {"production_version_id": None}
    assert client.get(base).json()["data"]["production_version_id"] is None
    assert client.post(first_url + "/production").status_code == 409
    assert client.post(second_url + "/production").json()["data"] == {"production_version_id": second["version_id"]}
    user.is_admin = False
    assert client.post(first_url + "/restore").status_code == 403
    user.is_admin = True
    response = client.post(first_url + "/restore")
    assert response.status_code == 200, response.text
    assert response.json()["data"] == {"production_version_id": first["version_id"]}
    assert all(item["status"] == "AVAILABLE" for item in client.get(base).json()["data"]["items"])


@pytest.mark.parametrize(("operation", "kind", "missing"), [
    ("production", "weight", True),
    ("restore", "weight", False),
    ("restore", "manifest", False),
])
def test_enabling_version_with_missing_or_changed_runtime_files_keeps_current_version(uploads, operation, kind, missing):
    connection, client, _, store = uploads
    first = upload(client, model_name="资产完整性模型").json()["data"]
    second = upload(client, valid_manifest(version="2.0.0"), model_id=first["model_id"]).json()["data"]
    base = f'/api/models/{first["model_id"]}/versions'
    with connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s", ("sha256:" + "c" * 64,))
        cursor.execute("SELECT storage_key, asset_index FROM system_model_versions WHERE id=%s", (second["version_id"],))
        storage_key, asset_index = cursor.fetchone()
    assert client.post(f'{base}/{first["version_id"]}/production').status_code == 200
    if operation == "restore":
        assert client.post(f'{base}/{second["version_id"]}/offline').status_code == 200
    path = store.asset_path(storage_key, next(asset["sha256"] for asset in asset_index if asset["kind"] == kind))
    if missing:
        path.unlink()
    else:
        original = path.read_bytes()
        path.write_bytes(bytes([original[0] ^ 1]) + original[1:])

    response = client.post(f'{base}/{second["version_id"]}/{operation}')
    assert response.status_code == 409, response.text
    assert ("缺失" if missing else "变化") in response.json()["detail"]
    data = client.get(base).json()["data"]
    assert data["production_version_id"] == first["version_id"]
    target = next(item for item in data["items"] if item["id"] == second["version_id"])
    assert target["status"] == ("OFFLINE" if operation == "restore" else "AVAILABLE")


def test_offlining_records_actor_and_time_without_blocking_account_or_model_deletion(uploads):
    connection, client, user, _ = uploads
    version = upload(client, model_name="停用记录模型").json()["data"]
    model_url = f'/api/models/{version["model_id"]}'
    path = f'{model_url}/versions/{version["version_id"]}'
    with connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s", ("sha256:" + "c" * 64,))
    assert client.post(path + "/production").status_code == 200
    assert client.post(path + "/offline").status_code == 200
    with connection.cursor() as cursor:
        cursor.execute("SELECT offlined_by, offlined_at FROM system_model_versions")
        recorded = cursor.fetchone()
    assert recorded[0] == user.id and recorded[1] is not None

    original_actor = user.id
    user.id = 2
    assert client.post(path + "/offline").status_code == 200
    assert client.post(path + "/restore").status_code == 200
    with connection.cursor() as cursor:
        cursor.execute("SELECT offlined_by, offlined_at FROM system_model_versions")
        assert cursor.fetchone() == recorded
        cursor.execute("DELETE FROM user_info WHERE id = %s", (original_actor,))

    assert client.post(path + "/offline").status_code == 200
    with connection.cursor() as cursor:
        cursor.execute("SELECT offlined_by, offlined_at FROM system_model_versions")
        actor, stopped_at = cursor.fetchone()
    assert actor == user.id and stopped_at >= recorded[1]
    assert client.delete(model_url).status_code == 200


def test_offline_during_file_verification_wins_before_production_commit(uploads):
    connection, client, _, store = uploads
    version = upload(client, model_name="并发停用模型").json()["data"]
    base = f'/api/models/{version["model_id"]}/versions'
    path = f'{base}/{version["version_id"]}'
    with connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s", ("sha256:" + "c" * 64,))

    checking_file, continue_checking = Event(), Event()

    class PausedStore(LocalModelAssetStore):
        def open_asset(self, key, sha256):
            checking_file.set()
            assert continue_checking.wait(10)
            return super().open_asset(key, sha256)

    client.app.dependency_overrides[get_model_asset_store] = lambda: PausedStore(store.root)
    with ThreadPoolExecutor(max_workers=2) as pool:
        switch = pool.submit(client.post, path + "/production")
        try:
            assert checking_file.wait(5)
            stop = pool.submit(client.post, path + "/offline").result(timeout=5)
            assert stop.status_code == 200, stop.text
        finally:
            continue_checking.set()
        conflict = switch.result(timeout=5)

    assert conflict.status_code == 409, conflict.text
    data = client.get(base).json()["data"]
    assert data["production_version_id"] is None
    assert data["items"][0]["status"] == "OFFLINE"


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
                        db, package, SlowStore(store.root), model_id=None, initiator_id=1,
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
        for script in ("011_model_package_assets.sql", "024_model_version_offline_audit.sql"):
            cursor.execute(Path("migrations", script).read_text(encoding="utf-8"))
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
    submission_id = uuid4()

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
                            db, package, store, model_id=None, initiator_id=1,
                            metadata=MLModelUpdateRequest(model_name="提交已持久化模型", description=None, tags=[]),
                            submission_id=submission_id,
                        )
        finally:
            await engine.dispose()

    asyncio.run(interrupted_commit())
    assert client.get("/api/models/list").json()["data"]["total"] == 1
    receipt = client.get(f"/api/models/uploads/{submission_id}").json()["data"]
    assert receipt["submission_id"] == str(submission_id)
    response = upload(client, submission_id=str(submission_id), model_name="提交已持久化模型")
    assert response.json()["data"] == receipt
    with connection.cursor() as cursor:
        cursor.execute("SELECT storage_key, asset_index FROM system_model_versions")
        key, assets = cursor.fetchone()
    weight = next(asset for asset in assets if asset["kind"] == "weight")
    with store.open_asset(key, weight["sha256"]) as source:
        assert source.read() == b"fixture-weight"
