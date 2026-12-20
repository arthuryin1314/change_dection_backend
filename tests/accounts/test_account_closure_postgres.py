import asyncio
from datetime import datetime, timezone

import pytest
from sqlalchemy import select, update

from models.Base import Base
from models.binary_change_results import BinaryChangeResult
from models.change_results import ChangeRequest, ChangeResult
from models.classification_results import ClassificationResult
from models.images import Image
from models.inference_jobs import InferenceJob
from models.users import User
from services.image import storage, upload_sessions
from services.resource import cleanup, recovery
from tests.support.accounts import VERIFIED_PHONE, authorization, login, mark_verified
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


@pytest.fixture
def closure_env(account_database, monkeypatch, tmp_path):
    client, _, version_id, sessions = account_database
    monkeypatch.setattr(cleanup, "OPERATION_DIR", tmp_path / "operations")
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "uploads")

    async def create_task_tables():
        async with sessions.begin() as db:
            connection = await db.connection()
            await connection.run_sync(Base.metadata.create_all, tables=[
                BinaryChangeResult.__table__, ChangeResult.__table__, ChangeRequest.__table__, InferenceJob.__table__,
            ], checkfirst=False)

    asyncio.run(create_task_tables())
    mark_verified(sessions, VERIFIED_PHONE)
    account = login(client, VERIFIED_PHONE)
    return client, sessions, account["userInfo"]["id"], authorization(account), version_id


def test_processing_identification_prevents_closure_and_keeps_the_session(closure_env):
    client, sessions, user_id, headers, _ = closure_env

    async def set_identification_status(status):
        async with sessions.begin() as db:
            await db.execute(update(ClassificationResult).where(ClassificationResult.user_id == user_id)
                             .values(status=status))

    asyncio.run(set_identification_status("PROCESSING"))
    busy = client.delete("/api/users/deleteUser", headers=headers)
    assert busy.status_code == 409
    assert busy.json() == {
        "code": 409, "message": "单期地物识别任务仍在处理或等待清理，请稍后再注销", "data": None,
    }
    profile = client.get("/api/users/info", headers=headers)
    assert profile.status_code == 200
    assert profile.json() == {
        "code": 200, "message": "获取用户信息成功", "data": {
            "id": user_id, "username": "既有普通用户", "telNum": VERIFIED_PHONE,
            "phone_verified": True, "is_admin": False,
        },
    }

    asyncio.run(set_identification_status("SUCCEEDED"))
    closed = client.delete("/api/users/deleteUser", headers=headers)
    assert closed.status_code == 200
    assert closed.json() == {"code": 200, "message": "注销成功", "data": {"id": user_id, "deleted_images": 1}}
    rejected = client.get("/api/users/info", headers=headers)
    assert rejected.status_code == 401
    assert rejected.json() == {"code": 401, "message": "token过期或无效", "data": None}


def test_preparing_comparison_prevents_closure(closure_env):
    client, sessions, user_id, headers, _ = closure_env

    async def prepare_comparison():
        async with sessions.begin() as db:
            now = datetime.now(timezone.utc)
            db.add(ChangeResult(
                request_id="d710c6e0-3a8b-44da-8cac-1fae94380ee1", user_id=user_id,
                calculation_version="1", grid_policy_version="1", status="PROCESSING",
                phase="PREPARING", lease_owner="test", started_at=now, heartbeat_at=now,
            ))

    asyncio.run(prepare_comparison())
    busy = client.delete("/api/users/deleteUser", headers=headers)
    assert busy.status_code == 409
    assert "分类对比" in busy.json()["message"]
    assert client.get("/api/users/info", headers=headers).status_code == 200


def test_identification_worker_cleanup_blocks_until_completed(closure_env):
    client, sessions, user_id, headers, version_id = closure_env

    async def record_failed_job():
        async with sessions.begin() as db:
            result_id = await db.scalar(update(ClassificationResult).where(ClassificationResult.user_id == user_id)
                                        .values(status="FAILED").returning(ClassificationResult.id))
            db.add(InferenceJob(
                id="f" * 32, result_id=result_id, version_id=version_id,
                image_path="test.tif", status="TIMEOUT", container_name="test-pending-container",
            ))

    async def finish_cleanup():
        async with sessions.begin() as db:
            job = await db.get(InferenceJob, "f" * 32)
            job.finish_cleanup()

    asyncio.run(record_failed_job())
    busy = client.delete("/api/users/deleteUser", headers=headers)
    assert busy.status_code == 409
    assert "等待清理" in busy.json()["message"]
    assert client.get("/api/users/info", headers=headers).status_code == 200

    asyncio.run(finish_cleanup())
    assert client.delete("/api/users/deleteUser", headers=headers).status_code == 200


def test_unresolved_upload_blocks_closure_until_recovery_checks_the_original_asset(closure_env, monkeypatch, tmp_path):
    client, sessions, user_id, headers, _ = closure_env
    image_path = tmp_path / "current.tif"
    image_path.write_bytes(b"still published")
    monkeypatch.setattr(storage, "IMAGE_DIR", tmp_path)

    async def record_commit_without_confirmation():
        async with sessions.begin() as db:
            image_id = await db.scalar(update(Image).where(Image.user_id == user_id)
                                       .values(img_path=str(image_path)).returning(Image.id))
        upload_id = upload_sessions.begin_upload_session(
            user_id, file_name="current.tif", file_size=1, chunk_size=1, total_chunks=1, file_hash="a" * 32,
        )["upload_id"]
        meta = upload_sessions.load_session(upload_id)
        meta.update(status="completing", operation="create", result_image_id=image_id, tif_path=str(image_path))
        upload_sessions.save_session(upload_id, meta)
        return upload_id

    upload_id = asyncio.run(record_commit_without_confirmation())
    busy = client.delete("/api/users/deleteUser", headers=headers)
    assert busy.status_code == 409
    assert "提交结果待核实" in busy.json()["message"]
    assert client.get("/api/users/info", headers=headers).status_code == 200

    asyncio.run(recovery.recover_cleanup_operations(sessions))
    assert upload_sessions.load_session(upload_id)["status"] == "completed"
    assert image_path.read_bytes() == b"still published"
    assert client.delete("/api/users/deleteUser", headers=headers).status_code == 200
    assert not image_path.exists()


@pytest.mark.parametrize("restart_cleanup", [False, True], ids=["immediate", "restart"])
def test_account_cleanup_preserves_assets_shared_by_a_surviving_account(
    closure_env, monkeypatch, tmp_path, restart_cleanup,
):
    client, sessions, user_id, headers, _ = closure_env
    monkeypatch.setattr(storage, "IMAGE_DIR", tmp_path)
    shared_path = tmp_path / "shared.tif"
    exclusive_path = tmp_path / "exclusive.tif"
    for path in (shared_path, exclusive_path):
        path.write_bytes(b"existing asset")

    async def record_original_assets():
        async with sessions.begin() as db:
            other_owner = await db.scalar(select(User.id).where(User.is_admin))
            db.add_all([
                Image(user_id=user_id, image_name="owned copy", img_path=str(shared_path)),
                Image(user_id=other_owner, image_name="surviving copy", img_path=str(shared_path)),
                Image(user_id=user_id, image_name="exclusive", img_path=str(exclusive_path)),
            ])

    async def interrupted_cleanup(*_args, **_kwargs):
        raise OSError("simulated restart before post-commit cleanup")

    asyncio.run(record_original_assets())
    if restart_cleanup:
        with monkeypatch.context() as failure:
            failure.setattr(cleanup, "finish_cleanup", interrupted_cleanup)
            assert client.delete("/api/users/deleteUser", headers=headers).status_code == 200
        assert exclusive_path.exists()
        asyncio.run(recovery.recover_cleanup_operations(sessions))
    else:
        assert client.delete("/api/users/deleteUser", headers=headers).status_code == 200
    assert shared_path.read_bytes() == b"existing asset"
    assert not exclusive_path.exists()
    assert not list(cleanup.OPERATION_DIR.glob("*.json"))


def test_ordinary_cleanup_and_cleanup_created_by_closure_do_not_block_it(closure_env, monkeypatch):
    client, sessions, user_id, headers, _ = closure_env

    async def recover_upload_while_layer_is_unavailable():
        upload_id = upload_sessions.begin_upload_session(
            user_id, file_name="not-published.tif", file_size=1, chunk_size=1, total_chunks=1, file_hash="b" * 32,
        )["upload_id"]
        meta = upload_sessions.load_session(upload_id)
        meta.update(status="completing", operation="create", result_image_id=-1, layer_name="unpublished-layer")
        upload_sessions.save_session(upload_id, meta)
        await recovery.recover_cleanup_operations(sessions)
        assert upload_sessions.load_session(upload_id)["status"] == "completing"
        return upload_id

    async def unavailable_layer(_name):
        raise OSError("GeoServer is unavailable")

    with monkeypatch.context() as unavailable:
        unavailable.setattr(cleanup, "delete_geotiff_layer", unavailable_layer)
        upload_id = asyncio.run(recover_upload_while_layer_is_unavailable())
        ordinary_id = cleanup.prepare_cleanup("image_delete", user_id, [], [], [], ["retired-layer"], [])
        unresolved = client.delete("/api/users/deleteUser", headers=headers)
        assert unresolved.status_code == 409
        assert "提交结果待核实" in unresolved.json()["message"]
        operation = cleanup.load_operation(ordinary_id)
        operation["status"] = "cleanup_pending"
        cleanup.save_operation(operation)
        prior_closure = cleanup.prepare_cleanup("user_image_delete", user_id, [], [], [], [], [])
        unrelated_journal = cleanup.OPERATION_DIR / ("d" * 32 + ".json")
        unrelated_journal.write_text("[", encoding="utf-8")

        response = client.delete("/api/users/deleteUser", headers=headers)
        assert response.status_code == 200
        assert cleanup.load_operation(ordinary_id)["status"] == "cleanup_pending"
        assert cleanup.load_operation(prior_closure)["status"] == "prepared"

    deleted_layers = []

    async def delete_layer(name):
        deleted_layers.append(name)

    monkeypatch.setattr(cleanup, "delete_geotiff_layer", delete_layer)
    asyncio.run(recovery.recover_cleanup_operations(sessions))
    assert deleted_layers == ["retired-layer", "unpublished-layer"]
    assert upload_sessions.load_session(upload_id)["status"] == "uploading"
    assert list(cleanup.OPERATION_DIR.glob("*.json")) == [unrelated_journal]
