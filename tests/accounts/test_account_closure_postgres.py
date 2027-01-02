import asyncio
from datetime import datetime, timedelta, timezone
import json
from pathlib import Path
import time
from uuid import uuid4

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from models.Base import Base
from models.binary_change_results import BinaryChangeRepair, BinaryChangeResult
from models.change_results import ChangeRequest, ChangeResult
from models.classification_results import ClassificationResult
from models.exports import VectorExport
from models.image_map_publications import ImageMapPublication
from models.images import Image
from models.inference_jobs import InferenceJob
from models.personal_tasks import PersonalTask
from models.system_models import SystemModelVersion
from models.users import User
from router.history import routes as history_routes
from services.image import storage, upload_sessions
from services.resource import cleanup, recovery
from tests.support.accounts import (
    ACCOUNT_CLOSURE_PATH, LEGACY_PASSWORD, VERIFIED_PHONE, account_closure_confirmation, authorization,
    confirm_account_closure, login, mark_verified,
)
from tests.support.boundaries import add_legacy_attachment, create_legacy_attachments
from tests.support.postgres import POSTGRES_MARKS
from tests.support.resource_cleanup import recover_in_fresh_process


pytestmark = POSTGRES_MARKS


@pytest.fixture
def closure_env(account_database, monkeypatch, tmp_path):
    client, _, version_id, sessions = account_database
    monkeypatch.setattr(cleanup, "OPERATION_DIR", tmp_path / "operations")
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "uploads")
    monkeypatch.setattr(storage, "IMAGE_DIR", tmp_path / "images")
    storage.IMAGE_DIR.mkdir()
    for key, directory in (
        ("CLASSIFICATION_RESULT_DIR", "classification"),
        ("CHANGE_RESULT_ARTIFACT_DIR", "comparison"),
        ("CHANGE_INPUT_SNAPSHOT_DIR", "snapshots"),
    ):
        monkeypatch.setenv(key, str(tmp_path / directory))

    async def create_task_tables():
        async with sessions.begin() as db:
            connection = await db.connection()
            await connection.run_sync(Base.metadata.create_all, tables=[
                BinaryChangeResult.__table__, PersonalTask.__table__, BinaryChangeRepair.__table__,
                ChangeResult.__table__, ChangeRequest.__table__, InferenceJob.__table__,
                VectorExport.__table__,
            ], checkfirst=False)

    asyncio.run(create_task_tables())
    mark_verified(sessions, VERIFIED_PHONE)
    account = login(client, VERIFIED_PHONE)
    return client, sessions, account["userInfo"]["id"], authorization(account), version_id


def test_closure_requires_a_new_confirmation_when_an_image_is_replaced_in_the_scope(closure_env):
    client, sessions, user_id, headers, _ = closure_env
    path = "/api/users/deleteUser"
    preview = client.get(path, headers=headers)
    assert preview.status_code == 200, preview.text
    previous = preview.json()["data"]
    assert previous["blockers"] == []
    assert previous["counts"]["images"] == 1

    async def replace_image_record():
        async with sessions.begin() as db:
            original = await db.scalar(select(Image).where(Image.user_id == user_id))
            await db.delete(original)
            db.add(Image(user_id=user_id, image_name="在另一个标签页保存的影像"))

    asyncio.run(replace_image_record())
    response = client.request("DELETE", path, headers=headers,
                              json={"confirmation_token": previous["confirmation_token"]})
    assert response.status_code == 409, response.text
    current = response.json()["data"]
    assert current["reason_code"] == "ACCOUNT_CLOSURE_PREVIEW_CHANGED"
    assert current["counts"]["images"] == 1
    assert client.get("/api/users/info", headers=headers).status_code == 200

    response = client.request("DELETE", path, headers=headers,
                              json={"confirmation_token": current["confirmation_token"]})
    assert response.status_code == 200, response.text
    assert client.get("/api/users/info", headers=headers).status_code == 401


def test_logout_keeps_owned_work_and_closure_reports_all_blockers_after_login(closure_env):
    client, sessions, user_id, headers, _ = closure_env

    async def accept_work():
        now = datetime.now(timezone.utc)
        async with sessions.begin() as db:
            image = await db.scalar(select(Image).where(Image.user_id == user_id))
            db.add(ImageMapPublication(
                id=uuid4(), user_id=user_id, image_id=image.id, content_version="c" * 32,
                source_path="original.tif", status="publishing",
            ))
            for task_id in (17, 19):
                db.add(VectorExport(
                    user_id=user_id, task_id=task_id, source="identification", result_id="7" * 32,
                    format="gpkg", status="running", source_key="0" * 64, created_at=now, updated_at=now,
                ))
            await db.execute(update(ClassificationResult).where(ClassificationResult.user_id == user_id)
                             .values(status="PROCESSING"))
            return image.id

    image_id = asyncio.run(accept_work())
    assert client.post("/api/users/logout", headers=headers).status_code == 200
    assert client.get(ACCOUNT_CLOSURE_PATH, headers=headers).status_code == 401
    headers = authorization(login(client, VERIFIED_PHONE))
    response = client.get(ACCOUNT_CLOSURE_PATH, headers=headers)
    assert response.status_code == 200, response.text
    expected = {
        "identification": {"kind": "identification", "count": 1, "targets": []},
        "map_publication": {"kind": "map_publication", "count": 1, "targets": [{"type": "image", "id": str(image_id)}]},
        "vector_export": {"kind": "vector_export", "count": 2, "targets": [
            {"type": "task", "id": "17"}, {"type": "task", "id": "19"},
        ]},
    }
    preview = response.json()["data"]
    assert {item["kind"]: item for item in preview["blockers"]} == expected
    assert preview["confirmation_token"] is None
    response = client.delete(ACCOUNT_CLOSURE_PATH, headers=headers)
    assert response.status_code == 409
    assert response.json()["data"]["blockers"] == preview["blockers"]

    async def finish_publication():
        async with sessions.begin() as db:
            await db.execute(update(ImageMapPublication).where(ImageMapPublication.image_id == image_id)
                             .values(status="ready"))

    asyncio.run(finish_publication())
    expected.pop("map_publication")
    preview = client.get(ACCOUNT_CLOSURE_PATH, headers=headers).json()["data"]
    assert {item["kind"]: item for item in preview["blockers"]} == expected
    assert preview["confirmation_token"] is None


def test_closure_confirmation_is_bound_to_the_account_and_the_login(closure_env):
    client, sessions, _, headers, _ = closure_env
    confirmation = account_closure_confirmation(client, headers=headers)
    admin_phone = "13900000072"
    mark_verified(sessions, admin_phone)
    admin = authorization(login(client, admin_phone, LEGACY_PASSWORD))
    response = confirm_account_closure(client, headers=admin, confirmation=confirmation)
    assert response.status_code == 409
    assert response.json()["data"]["reason_code"] == "ACCOUNT_CLOSURE_PREVIEW_REQUIRED"
    assert client.get("/api/users/info", headers=admin).status_code == 200

    assert client.post("/api/users/logout", headers=headers).status_code == 200
    renewed = authorization(login(client, VERIFIED_PHONE))
    response = confirm_account_closure(client, headers=renewed, confirmation=confirmation)
    assert response.status_code == 409
    assert response.json()["data"]["reason_code"] == "ACCOUNT_CLOSURE_PREVIEW_REQUIRED"
    assert client.get("/api/users/info", headers=renewed).status_code == 200


def test_closure_rolls_back_when_a_cleanup_becomes_unresolved_after_the_initial_check(closure_env, monkeypatch):
    from crud.image import records as image_records

    client, sessions, user_id, headers, _ = closure_env
    confirmation = account_closure_confirmation(client, headers=headers)
    delete_images = image_records.delete_images
    pending = []

    async def delete_with_concurrent_cleanup(db, images):
        await delete_images(db, images)
        pending.append(cleanup.prepare_cleanup("image_delete", user_id, [], [], []))

    with monkeypatch.context() as racing:
        racing.setattr(image_records, "delete_images", delete_with_concurrent_cleanup)
        response = confirm_account_closure(client, headers=headers, confirmation=confirmation)
    assert response.status_code == 409, response.text
    assert response.json()["data"]["blockers"] == [{"kind": "cleanup", "count": 1, "targets": []}]
    assert client.get("/api/users/info", headers=headers).status_code == 200
    assert client.get(ACCOUNT_CLOSURE_PATH, headers=headers).json()["data"]["counts"]["images"] == 1
    assert {operation.stem for operation in cleanup.OPERATION_DIR.glob("*.json")} == set(pending)

    asyncio.run(recovery.recover_cleanup_operations(sessions))
    assert confirm_account_closure(client, headers=headers).status_code == 200


def test_processing_identification_prevents_closure_and_keeps_the_session(closure_env):
    client, sessions, user_id, headers, _ = closure_env

    async def set_identification_status(status):
        async with sessions.begin() as db:
            await db.execute(update(ClassificationResult).where(ClassificationResult.user_id == user_id)
                             .values(status=status))

    asyncio.run(set_identification_status("PROCESSING"))
    busy = client.delete("/api/users/deleteUser", headers=headers)
    assert busy.status_code == 409
    assert busy.json()["data"]["reason_code"] == "ACCOUNT_CLOSURE_BLOCKED"
    assert busy.json()["data"]["blockers"] == [{"kind": "identification", "count": 1, "targets": []}]
    profile = client.get("/api/users/info", headers=headers)
    assert profile.status_code == 200
    assert profile.json() == {
        "code": 200, "message": "获取用户信息成功", "data": {
            "id": user_id, "username": "既有普通用户", "telNum": VERIFIED_PHONE,
            "phone_verified": True, "is_admin": False,
        },
    }

    asyncio.run(set_identification_status("SUCCEEDED"))
    closed = confirm_account_closure(client, headers=headers)
    assert closed.status_code == 200
    assert closed.json() == {"code": 200, "message": "注销成功", "data": {"id": user_id, "deleted_images": 1}}
    rejected = client.get("/api/users/info", headers=headers)
    assert rejected.status_code == 401
    assert rejected.json() == {
        "code": 401, "message": "请重新登录后继续操作", "data": {"error_code": "AUTH_REQUIRED"},
    }


def test_closure_invalidates_only_the_closed_accounts_vector_files(closure_env):
    client, sessions, user_id, headers, _ = closure_env

    async def seed_completed_exports():
        now = datetime.now(timezone.utc)
        async with sessions.begin() as db:
            other_id = await db.scalar(select(User.id).where(User.is_admin))
            db.add_all([
                VectorExport(
                    user_id=owner, task_id=owner, source="identification", result_id="a" * 32, format="gpkg",
                    status="ready", source_name="私有影像", source_key="0" * 64, size_bytes=4096,
                    created_at=now, updated_at=now, expires_at=now + timedelta(hours=24),
                )
                for owner in (user_id, other_id)
            ])
            return other_id

    other_id = asyncio.run(seed_completed_exports())
    closed = confirm_account_closure(client, headers=headers)
    assert closed.status_code == 200, closed.text

    async def statuses():
        async with sessions() as db:
            rows = await db.scalars(select(VectorExport).where(VectorExport.user_id.in_((user_id, other_id))))
            return {row.user_id: row.status for row in rows}

    assert asyncio.run(statuses()) == {user_id: "unavailable", other_id: "ready"}


def test_closure_cleans_all_owned_results_after_source_image_is_gone(closure_env, tmp_path):
    client, sessions, user_id, headers, version_id = closure_env
    classification = tmp_path / "classification"
    comparison = tmp_path / "comparison"
    snapshots = tmp_path / "snapshots"
    binary_id = "b" * 32

    async def record_results():
        async with sessions.begin() as db:
            now = datetime.now(timezone.utc)
            original = await db.scalar(select(Image).where(Image.user_id == user_id))
            await db.delete(original)
            owned = ChangeResult(
                request_id="d710c6e0-3a8b-44da-8cac-1fae94380ee1", user_id=user_id,
                calculation_version="1", grid_policy_version="1", status="FAILED",
                phase="FAILED", lease_owner="test", started_at=now, heartbeat_at=now,
            )
            other_owner = await db.scalar(select(User.id).where(User.is_admin))
            db.add_all([
                owned,
                BinaryChangeResult(id=binary_id, user_id=user_id, identity_sha256="a" * 64, inputs=[], model={}),
                BinaryChangeResult(id="c" * 32, user_id=other_owner, identity_sha256="a" * 64, inputs=[], model={}),
            ])
            await db.flush()
            return owned.id

    change_id = asyncio.run(record_results())
    private_files = [
        classification / ("7" * 32) / "classes.tif",
        classification / ("7" * 32) / "valid_mask.tif",
        comparison / str(change_id) / "transition.tif",
        snapshots / str(change_id) / "before.tif",
        comparison / "binary-change" / binary_id / "binary.tif",
    ]
    shared_model = tmp_path / "models" / "version" / "weights.pth"
    other_binary = comparison / "binary-change" / ("c" * 32) / "binary.tif"
    for path in [*private_files, shared_model, other_binary]:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(b"stored contents")

    response = confirm_account_closure(client, headers=headers)
    assert response.status_code == 200
    assert response.json()["data"] == {"id": user_id, "deleted_images": 0}
    assert not any(path.exists() for path in private_files)
    assert shared_model.read_bytes() == other_binary.read_bytes() == b"stored contents"

    async def check_database():
        async with sessions() as db:
            assert await db.get(ClassificationResult, "7" * 32) is None
            assert await db.get(ChangeResult, change_id) is None
            assert await db.get(BinaryChangeResult, binary_id) is None
            assert await db.get(BinaryChangeResult, "c" * 32) is not None
            assert await db.get(SystemModelVersion, version_id) is not None

    asyncio.run(check_database())


def test_closure_removes_files_kept_under_a_deleted_identification_record(closure_env, tmp_path):
    client, sessions, user_id, headers, _ = closure_env
    original = tmp_path / "classification" / ("1" * 32)
    original.mkdir(parents=True)
    classes, mask = original / "classes.tif", original / "valid_mask.tif"
    classes.write_bytes(b"shared classes")
    mask.write_bytes(b"shared mask")

    async def register_shared_paths():
        async with sessions.begin() as db:
            await db.execute(update(ClassificationResult).where(ClassificationResult.user_id == user_id).values(
                classes_path=str(classes), valid_mask_path=str(mask),
            ))

    asyncio.run(register_shared_paths())
    response = confirm_account_closure(client, headers=headers)
    assert response.status_code == 200, response.text
    assert not original.exists()


def test_failed_history_cleanup_survives_closure_and_fresh_process_without_deleting_replacements(
    closure_env, monkeypatch, tmp_path,
):
    client, sessions, user_id, headers, version_id = closure_env
    client.app.include_router(history_routes.router)
    root = tmp_path / "classification"
    result_dir = root / ("7" * 32)
    result_dir.mkdir(parents=True)
    classes, mask = (result_dir / name for name in ("classes.tif", "valid_mask.tif"))
    for path in (classes, mask):
        path.write_bytes(b"historical result")
    images = storage.IMAGE_DIR
    original_image = images / "original.tif"
    original_image.write_bytes(b"owned image")
    comparison = tmp_path / "comparison"
    snapshots = tmp_path / "snapshots"

    async def seed():
        async with sessions.begin() as db:
            await db.execute(update(Image).where(Image.user_id == user_id)
                             .values(img_path=str(original_image), layer_name="owned-layer"))
            now = datetime.now(timezone.utc)
            result = ChangeResult(
                request_id="d710c6e0-3a8b-44da-8cac-1fae94380ee1", user_id=user_id,
                calculation_version="1", grid_policy_version="1", status="SUCCEEDED",
                phase="SUCCEEDED", lease_owner="test", started_at=now, heartbeat_at=now, completed_at=now,
            )
            db.add(result)
            await db.flush()
            return await db.scalar(text("SELECT current_schema()")), result.id

    schema, comparison_id = asyncio.run(seed())
    artifact = comparison / str(comparison_id) / "transition.tif"
    snapshot = snapshots / str(comparison_id) / "before.tif"
    for path in (artifact, snapshot):
        path.parent.mkdir(parents=True)
        path.write_bytes(b"historical comparison")

    legacy_path = images / "legacy-replaced.tif"
    legacy_path.write_bytes(b"newer than legacy cleanup")
    cleanup.OPERATION_DIR.mkdir()
    legacy_id = "9" * 32
    (cleanup.OPERATION_DIR / f"{legacy_id}.json").write_text(json.dumps({
        "operation_id": legacy_id, "kind": "image_delete", "user_id": user_id, "status": "cleanup_pending",
        "created_at": int(time.time()) - 10, "image_paths": [str(legacy_path)], "layer_names": ["legacy-layer"],
    }), encoding="utf-8")
    abandoned_upload = images / "abandoned-upload.tif"
    abandoned_upload.write_bytes(b"old upload that never committed")
    time.sleep(1.05)
    upload_id = upload_sessions.begin_upload_session(
        user_id, file_name=abandoned_upload.name, file_size=1, chunk_size=1, total_chunks=1, file_hash="b" * 32,
    )["upload_id"]
    meta = upload_sessions.load_session(upload_id)
    meta.update(status="completing", operation="create", result_image_id=-1, tif_path=str(abandoned_upload),
                layer_name="legacy-upload-layer")
    upload_sessions.save_session(upload_id, meta)

    def delete_history(history_url, result_id):
        preview = client.post(f"{history_url}/delete-preview", headers=headers, json={"result_ids": [result_id]})
        assert preview.status_code == 200
        token = preview.json()["data"]["confirmation_token"]
        confirmed = client.post(f"{history_url}/delete-confirm", headers=headers, json={"confirmation_token": token})
        assert confirmed.status_code == 200
        assert confirmed.json()["data"]["deleted_ids"] == [result_id]

    unlink = Path.unlink

    def occupied_file(path, *args, **kwargs):
        if path in (classes, mask, snapshot, abandoned_upload):
            raise PermissionError("历史文件仍在被占用")
        return unlink(path, *args, **kwargs)

    async def geoserver_unavailable(_name):
        raise OSError("GeoServer 暂不可用")

    with monkeypatch.context() as unavailable:
        unavailable.setattr(Path, "unlink", occupied_file)
        unavailable.setattr(cleanup, "delete_geotiff_layer", geoserver_unavailable)
        delete_history("/api/identification-results/history", "7" * 32)
        delete_history("/api/change-results/history", comparison_id)
        assert classes.exists() and mask.exists()
        assert not artifact.exists() and snapshot.exists()
        history_records = [cleanup.load_operation(path.stem) for path in cleanup.OPERATION_DIR.glob("*.json")]
        assert [operation["status"] for operation in history_records] == ["cleanup_pending"] * 3
        assert client.delete("/api/users/deleteUser", headers=headers).status_code == 409
        asyncio.run(recovery.recover_cleanup_operations(sessions))
        assert upload_sessions.load_session(upload_id)["ownership_verified"] is True
        assert confirm_account_closure(client, headers=headers).status_code == 200
        assert client.get("/api/users/info", headers=headers).status_code == 401
        assert len(list(cleanup.OPERATION_DIR.glob("*.json"))) == 4

    for path in (classes, artifact, abandoned_upload):
        path.parent.mkdir(parents=True, exist_ok=True)
        replacement = path.with_suffix(".replacement")
        replacement.write_bytes(b"new asset at an identical path")
        replacement.replace(path)
    recover_in_fresh_process(tmp_path, schema, "owned-layer", "legacy-layer", "legacy-upload-layer")
    assert all(path.read_bytes() == b"new asset at an identical path" for path in (classes, artifact, abandoned_upload))
    assert legacy_path.read_bytes() == b"newer than legacy cleanup"
    assert not any(path.exists() for path in (mask, snapshot, original_image))
    assert upload_sessions.find_session(upload_id) is None
    assert not list(cleanup.OPERATION_DIR.glob("*.json"))

    async def check_database():
        async with sessions() as db:
            assert await db.get(User, user_id) is None
            assert await db.get(ClassificationResult, "7" * 32) is None
            assert await db.get(ChangeResult, comparison_id) is None
            assert await db.get(SystemModelVersion, version_id) is not None

    asyncio.run(check_database())


@pytest.mark.parametrize("mapping_status", [None, "RUNNING", "RECOVERY_PENDING"])
def test_unfinished_comparison_prevents_closure(closure_env, mapping_status):
    client, sessions, user_id, headers, _ = closure_env

    async def prepare_comparison():
        async with sessions.begin() as db:
            now = datetime.now(timezone.utc)
            db.add(ChangeResult(
                request_id="d710c6e0-3a8b-44da-8cac-1fae94380ee1", user_id=user_id,
                calculation_version="1", grid_policy_version="1", status="PROCESSING",
                phase="PREPARING" if mapping_status is None else "GENERATING_ARTIFACTS",
                lease_owner="test", started_at=now, heartbeat_at=now, mapping_status=mapping_status,
                calculated_at=now if mapping_status is not None else None,
                matrix_m2=[[0] * 6 for _ in range(6)] if mapping_status is not None else None,
            ))

    asyncio.run(prepare_comparison())
    busy = client.delete("/api/users/deleteUser", headers=headers)
    assert busy.status_code == 409
    assert "分类对比" in busy.json()["message"]
    assert client.get("/api/users/info", headers=headers).status_code == 200


@pytest.mark.parametrize("job_status, blocker_kind", [("TIMEOUT", "identification"), ("SUCCEEDED", "cleanup")])
def test_identification_worker_cleanup_blocks_until_completed(closure_env, job_status, blocker_kind):
    client, sessions, user_id, headers, version_id = closure_env

    async def record_unsettled_job():
        async with sessions.begin() as db:
            result_id = await db.scalar(update(ClassificationResult).where(ClassificationResult.user_id == user_id)
                                        .values(status="SUCCEEDED" if job_status == "SUCCEEDED" else "FAILED")
                                        .returning(ClassificationResult.id))
            db.add(InferenceJob(
                id="f" * 32, result_id=result_id, version_id=version_id,
                image_path="test.tif", status=job_status, container_name="test-pending-container",
            ))

    async def finish_cleanup():
        async with sessions.begin() as db:
            job = await db.get(InferenceJob, "f" * 32)
            job.finish_cleanup()

    asyncio.run(record_unsettled_job())
    busy = client.delete("/api/users/deleteUser", headers=headers)
    assert busy.status_code == 409
    assert busy.json()["data"]["blockers"] == [{"kind": blocker_kind, "count": 1, "targets": []}]
    assert client.get("/api/users/info", headers=headers).status_code == 200

    asyncio.run(finish_cleanup())
    assert confirm_account_closure(client, headers=headers).status_code == 200


def test_unresolved_upload_blocks_closure_until_recovery_checks_the_original_asset(closure_env):
    client, sessions, user_id, headers, _ = closure_env
    image_path = storage.IMAGE_DIR / "current.tif"
    image_path.write_bytes(b"still published")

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
    assert "cleanup" in {item["kind"] for item in busy.json()["data"]["blockers"]}
    assert client.get("/api/users/info", headers=headers).status_code == 200

    asyncio.run(recovery.recover_cleanup_operations(sessions))
    assert upload_sessions.load_session(upload_id)["status"] == "completed"
    assert image_path.read_bytes() == b"still published"
    assert confirm_account_closure(client, headers=headers).status_code == 200
    assert not image_path.exists()


@pytest.mark.parametrize("restart_cleanup, overlaps_original", [(False, False), (True, True)],
                         ids=["immediate", "restart-overlap"])
def test_account_cleanup_preserves_assets_shared_by_a_surviving_account(
    closure_env, monkeypatch, tmp_path, restart_cleanup, overlaps_original,
):
    client, sessions, user_id, headers, _ = closure_env
    shared_path = storage.IMAGE_DIR / "shared.tif"
    exclusive_path = storage.IMAGE_DIR / "exclusive.tif"
    for path in (shared_path, exclusive_path):
        path.write_bytes(b"existing asset")
    legacy_boundary = tmp_path / "shapefiles" / "exclusive.shp"
    legacy_boundary.parent.mkdir()
    legacy_boundary.write_bytes(b"legacy boundary")
    result_directory = tmp_path / "classification" / ("7" * 32)
    result_directory.mkdir(parents=True)
    result = result_directory / "classes.tif"
    result.write_bytes(b"owned result")
    boundary_in_result = result_directory / "unarchived.dbf"
    boundary_in_result.write_bytes(b"legacy attributes")

    async def record_original_assets():
        async with sessions.begin() as db:
            other_owner = await db.scalar(select(User.id).where(User.is_admin))
            exclusive = Image(user_id=user_id, image_name="exclusive", img_path=str(exclusive_path))
            db.add_all([
                Image(user_id=user_id, image_name="owned copy", img_path=str(shared_path)),
                Image(user_id=other_owner, image_name="surviving copy", img_path=str(shared_path)),
                exclusive,
            ])
            await db.flush()
            await add_legacy_attachment(db, exclusive.id, shp_path=str(legacy_boundary),
                                        dbf_path=str(boundary_in_result),
                                        prj_path=str(exclusive_path) if overlaps_original else None)

    async def interrupted_cleanup(*_args, **_kwargs):
        raise OSError("simulated restart before post-commit cleanup")

    asyncio.run(create_legacy_attachments(sessions))
    asyncio.run(record_original_assets())
    if restart_cleanup:
        with monkeypatch.context() as failure:
            failure.setattr(cleanup, "finish_cleanup", interrupted_cleanup)
            assert confirm_account_closure(client, headers=headers).status_code == 200
        assert exclusive_path.exists()
        asyncio.run(recovery.recover_cleanup_operations(sessions))
    else:
        assert confirm_account_closure(client, headers=headers).status_code == 200
    assert shared_path.read_bytes() == b"existing asset"
    assert exclusive_path.exists() == overlaps_original
    assert legacy_boundary.read_bytes() == b"legacy boundary"
    assert boundary_in_result.read_bytes() == b"legacy attributes"
    assert not result.exists()
    assert not list(cleanup.OPERATION_DIR.glob("*.json"))


@pytest.mark.parametrize("commit_succeeds", [False, True], ids=["rollback", "lost-acknowledgement"])
def test_recovery_uses_durable_account_state_after_commit_error(closure_env, monkeypatch, tmp_path, commit_succeeds):
    client, sessions, user_id, headers, _ = closure_env
    image_path = storage.IMAGE_DIR / "mine.tif"
    result_path = tmp_path / "classification" / ("7" * 32) / "classes.tif"
    result_path.parent.mkdir(parents=True)
    for path in (image_path, result_path):
        path.write_bytes(b"original")

    async def seed():
        async with sessions.begin() as db:
            await db.execute(update(Image).where(Image.user_id == user_id)
                             .values(img_path=str(image_path), layer_name="my-layer"))

    asyncio.run(seed())
    commit = AsyncSession.commit
    deleted_layers = []

    async def delete_layer(name):
        deleted_layers.append(name)

    async def lose_acknowledgement(db):
        if commit_succeeds:
            await commit(db)
        else:
            await db.rollback()
        raise OSError("数据库未确认注销请求")

    monkeypatch.setattr(cleanup, "delete_geotiff_layer", delete_layer)
    with monkeypatch.context() as fault:
        fault.setattr(AsyncSession, "commit", lose_acknowledgement)
        response = confirm_account_closure(client, headers=headers)
    assert response.status_code == 500
    assert image_path.read_bytes() == result_path.read_bytes() == b"original"
    assert deleted_layers == []
    assert list(cleanup.OPERATION_DIR.glob("*.json"))

    asyncio.run(recovery.recover_cleanup_operations(sessions))
    asyncio.run(recovery.recover_cleanup_operations(sessions))

    assert client.get("/api/users/info", headers=headers).status_code == (401 if commit_succeeds else 200)
    assert image_path.exists() == result_path.exists() == (not commit_succeeds)
    assert deleted_layers == (["my-layer"] if commit_succeeds else [])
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
        ordinary_id = cleanup.prepare_cleanup("image_delete", user_id, [], [], ["retired-layer"])
        unresolved = client.delete("/api/users/deleteUser", headers=headers)
        assert unresolved.status_code == 409
        assert "cleanup" in {item["kind"] for item in unresolved.json()["data"]["blockers"]}
        operation = cleanup.load_operation(ordinary_id)
        operation["status"] = "cleanup_pending"
        cleanup.save_operation(operation)
        prior_closure = cleanup.prepare_cleanup("user_image_delete", user_id, [], [], [])
        unrelated_journal = cleanup.OPERATION_DIR / ("d" * 32 + ".json")
        unrelated_journal.write_text("[", encoding="utf-8")

        response = confirm_account_closure(client, headers=headers)
        assert response.status_code == 200
        assert cleanup.load_operation(ordinary_id)["status"] == "cleanup_pending"
        assert cleanup.load_operation(prior_closure)["status"] == "prepared"

    deleted_layers = []

    async def delete_layer(name):
        deleted_layers.append(name)

    monkeypatch.setattr(cleanup, "delete_geotiff_layer", delete_layer)
    asyncio.run(recovery.recover_cleanup_operations(sessions))
    asyncio.run(recovery.recover_cleanup_operations(sessions))
    assert deleted_layers == ["retired-layer", "unpublished-layer"]
    assert upload_sessions.find_session(upload_id) is None
    assert list(cleanup.OPERATION_DIR.glob("*.json")) == [unrelated_journal]
