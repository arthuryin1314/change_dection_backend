import asyncio
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path
from threading import Event
from uuid import uuid4

import pytest
import rasterio
from asyncpg import ConnectionDoesNotExistError
from fastapi import FastAPI
from fastapi.testclient import TestClient
from rasterio.transform import from_origin
from sqlalchemy import create_engine, delete, select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from config.db_config import async_engine
from crud.change import results as change_crud
from models.change_results import ChangeRequest, ChangeResult
from models.classification_results import ClassificationResult
from models.users import User
from router.identification import results as identification_results
from router.change import routes as change_results
from router.history import routes as history
from services.change import mapping_execution, orchestration, submissions
from services.change.submissions import claim_submission
from services.image import upload_sessions
from services.resource import cleanup, recovery
from tests.support.binary_change import BinaryContainers, consumer, pair, register_binary, submit
from tests.support.inference import Containers, register, worker
from utils.web.exception_handler import register_exception_handlers
from utils.security.jwt_utils import create_access_token
from tests.support.postgres import POSTGRES_MARKS
from tests.support.resource_cleanup import recover_in_fresh_process


pytestmark = POSTGRES_MARKS

IDENTIFICATION_HISTORY = "/api/identification-results/history"
COMPARISON_HISTORY = "/api/change-results/history"


def _new_user():
    suffix = uuid4().hex
    return User(username=suffix, phone=f"9{int(suffix[:11], 16):014d}", password="unused")


def _create_users(db, count):
    users = [_new_user() for _ in range(count)]
    db.add_all(users)
    db.flush()
    db.info["history_test_users"] = [user.id for user in users]
    return users


def _identification(owner_id):
    now = datetime.now(timezone.utc)
    return ClassificationResult(
        id=uuid4().hex, user_id=owner_id, identity_sha256=uuid4().hex,
        image_content_sha256="a" * 64, weight_content_sha256="b" * 64,
        inference_parameters={}, classification_scheme_version="1", pipeline_version="1",
        grid_policy_version="1", status="SUCCEEDED", lease_owner="test",
        started_at=now, heartbeat_at=now, completed_at=now,
    )


def _comparison(owner_id, before_id, *, status="SUCCEEDED"):
    now = datetime.now(timezone.utc)
    return ChangeResult(
        user_id=owner_id, request_id=str(uuid4()), before_result_id=before_id,
        before_snapshot={"source": {"image": {"name": "前期影像"}}},
        after_snapshot={"source": {"image": {"name": "后期影像"}}},
        calculation_version="1", grid_policy_version="1", status=status, phase=status,
        lease_owner="test", started_at=now, heartbeat_at=now, completed_at=now,
    )


def _auth(user_id):
    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


@pytest.fixture
def deletion_env(monkeypatch, tmp_path):
    asyncio.run(async_engine.dispose(close=False))
    root = tmp_path / "classifications"
    monkeypatch.setenv("CLASSIFICATION_RESULT_DIR", str(root))
    monkeypatch.setenv("CHANGE_RESULT_ARTIFACT_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("CHANGE_INPUT_SNAPSHOT_DIR", str(tmp_path / "snapshots"))
    monkeypatch.setattr(cleanup, "OPERATION_DIR", tmp_path / "operations")
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "uploads")
    app = FastAPI()
    register_exception_handlers(app)
    app.include_router(history.router)
    app.include_router(identification_results.router)
    app.include_router(change_results.router)
    engine = create_engine(os.environ["DATABASE_URL"].replace("+asyncpg", "+psycopg2", 1))
    try:
        with Session(engine, expire_on_commit=False) as db, TestClient(app) as client:
            try:
                yield db, client, root
            finally:
                db.rollback()
                for name in db.info.get("history_test_triggers", ()):
                    db.execute(text(f"DROP TRIGGER {name} ON classification_results"))
                    db.execute(text(f"DROP FUNCTION {name}()"))
                db.execute(delete(User).where(User.id.in_(db.info.get("history_test_users", ()))))
                db.commit()
    finally:
        engine.dispose()
        asyncio.run(async_engine.dispose(close=False))


def _preview_confirmation(client, owner_id, *result_ids):
    response = client.post(f"{IDENTIFICATION_HISTORY}/delete-preview", headers=_auth(owner_id),
                           json={"result_ids": list(result_ids)})
    assert response.status_code == 200
    assert response.json()["data"]["deletable_ids"] == list(result_ids)
    return {"confirmation_token": response.json()["data"]["confirmation_token"]}


def test_identification_cleanup_waits_for_the_last_file_reference(deletion_env):
    db, client, root = deletion_env
    [owner] = _create_users(db, 1)
    first, second = _identification(owner.id), _identification(owner.id)
    output = root / first.id
    output.mkdir(parents=True)
    classes, mask = output / "classes.tif", output / "valid_mask.tif"
    classes.write_bytes(b"shared classes")
    mask.write_bytes(b"shared mask")
    for row in (first, second):
        row.classes_path, row.valid_mask_path = str(classes), str(mask)
    db.add_all([first, second])
    db.commit()

    for result, remaining in ((first, second), (second, None)):
        plan = client.post(f"{IDENTIFICATION_HISTORY}/delete-preview", headers=_auth(owner.id),
                           json={"result_ids": [result.id]}).json()["data"]
        (output_impact,) = [item for item in plan["impacts"] if item["kind"] in ("result_artifact", "classification_source")]
        assert output_impact["action"] == ("keep" if remaining is not None else "delete")
        response = client.post(
            f"{IDENTIFICATION_HISTORY}/delete-confirm", headers=_auth(owner.id),
            json={"confirmation_token": plan["confirmation_token"]},
        )
        assert response.status_code == 200, response.text
        assert response.json()["data"] == {"deleted_ids": [result.id], "skipped": []}
        if remaining is not None:
            assert client.get(f"{IDENTIFICATION_HISTORY}/{remaining.id}", headers=_auth(owner.id)).status_code == 200
            assert classes.read_bytes() == b"shared classes"
            assert mask.read_bytes() == b"shared mask"
    assert not output.exists()


@pytest.mark.parametrize("map_fails", [False, True], ids=["complete", "matrix-only"])
def test_deleting_comparison_preserves_both_automatically_classified_records(inference_env, monkeypatch, map_fails):
    env = inference_env
    scheduled = []
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: scheduled.append(args))
    monkeypatch.setattr(orchestration, "AsyncSessionLocal", env.sessions)
    monkeypatch.setenv("CHANGE_INPUT_SNAPSHOT_DIR", str(env.root / "snapshots"))
    with rasterio.open(env.source, "r+") as source:
        source.crs = "EPSG:4326"
        source.transform = from_origin(121, 32, 0.00001, 0.00001)
    with env.connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO images (user_id, image_name, img_path) VALUES (%s, '后期影像', %s) RETURNING id",
            (env.user.id, str(env.source)),
        )
        after_image_id, = cursor.fetchone()
    model = register(env)
    created = env.client.post("/api/change-results", json={
        "request_id": str(uuid4()), "model_id": model["model_id"],
        "before_image_id": env.image_id, "after_image_id": after_image_id,
    })
    assert created.status_code == 202, created.text
    comparison_id = created.json()["data"]["result_id"]
    classification = worker(env, Containers())
    assert asyncio.run(classification.run_once())
    assert not asyncio.run(classification.run_once())
    [orchestration_args] = scheduled
    if map_fails:
        def fail_mapping(*args, **kwargs):
            raise OSError("isolated mapping volume failed")

        monkeypatch.setattr(mapping_execution, "_prepare", fail_mapping)
    asyncio.run(orchestration.run_change_orchestration(*orchestration_args))
    saved = env.client.get(f"{COMPARISON_HISTORY}/{comparison_id}")
    assert saved.status_code == 200, saved.text
    periods = saved.json()["data"]["periods"]
    record_ids = [periods[period]["result_id"] for period in ("before", "after")]
    assert len(set(record_ids)) == 2

    mapping_status = "FAILED" if map_fails else "SUCCEEDED"
    history_params = {"mode": "classification", "page_size": 1}
    history_page = env.client.get(f"{COMPARISON_HISTORY}/unified", params=history_params).json()["data"]
    assert history_page["total"] == 1
    assert [(item["result_id"], item["mapping_status"]) for item in history_page["items"]] == [
        (comparison_id, mapping_status),
    ]
    second_page = env.client.get(f"{COMPARISON_HISTORY}/unified", params={**history_params, "page": 2}).json()["data"]
    assert (second_page["total"], second_page["items"]) == (1, [])

    deletion = env.client.delete(f"/api/models/{model['model_id']}")
    assert deletion.status_code == 409, deletion.text
    model_refs = deletion.json()["data"]["versions"][0]["accounts"][0]["records"]
    assert {"record_type": "classification_comparison_history", "count": 1} in model_refs

    if map_fails:
        (message,) = env.client.get("/api/notifications").json()["data"]["items"]
        assert message["outcome"] == "partial"
        message_path = f"/api/notifications/{message['id']}/open"
        opened = env.client.post(message_path).json()["data"]
        task_path = f"/api/tasks/{opened['target']['task_id']}"
        task = env.client.get(task_path).json()["data"]
        assert task["status"] == task["attempts"][0]["status"] == "PARTIAL"
        assert task["target"]["history_available"] is True
        assert task["target"]["result_id"] == str(comparison_id)
        assert env.client.post(f"{task_path}/removal-preview").status_code == 409
        failed = env.client.get("/api/tasks", params={"status": "failed"}).json()["data"]
        assert failed["items"] == []

    blocked = env.client.post(f"{IDENTIFICATION_HISTORY}/delete-preview", json={"result_ids": record_ids})
    assert blocked.status_code == 200, blocked.text
    plan = blocked.json()["data"]
    assert plan["deletable_ids"] == []
    assert [excluded["result_id"] for excluded in plan["excluded"]] == record_ids
    for excluded in plan["excluded"]:
        assert excluded["reason"] == "REFERENCED"
        assert [ref["result_id"] for ref in excluded["references"]] == [comparison_id]

    preview = env.client.post(f"{COMPARISON_HISTORY}/delete-preview", json={"result_ids": [comparison_id]})
    assert preview.status_code == 200, preview.text
    deleted = env.client.post(f"{COMPARISON_HISTORY}/delete-confirm", json={
        "confirmation_token": preview.json()["data"]["confirmation_token"],
    })
    assert deleted.status_code == 200, deleted.text
    assert deleted.json()["data"] == {"deleted_ids": [comparison_id], "skipped": []}
    if map_fails:
        assert env.client.post(message_path).json()["data"]["target"]["status"] == "deleted"
    for record_id in record_ids:
        detail = env.client.get(f"{IDENTIFICATION_HISTORY}/{record_id}")
        assert detail.status_code == 200, detail.text
        assert detail.json()["data"]["render_status"] == "AVAILABLE"


def test_deleted_comparison_number_can_be_checked_and_cannot_be_replayed(deletion_env):
    db, client, _ = deletion_env
    owner, other = _create_users(db, 2)
    result = _comparison(owner.id, None)
    db.add(result)
    db.commit()
    headers = _auth(owner.id)
    preview = client.post(f"{COMPARISON_HISTORY}/delete-preview", headers=headers, json={"result_ids": [result.id]})
    assert preview.status_code == 200
    deleted = client.post(f"{COMPARISON_HISTORY}/delete-confirm", headers=headers, json={
        "confirmation_token": preview.json()["data"]["confirmation_token"],
    })
    assert deleted.json()["data"]["deleted_ids"] == [result.id]

    path = f"/api/change-results/{result.request_id}"
    checked = client.get(path, headers=headers)
    replayed = client.post("/api/change-results", headers=headers, json={
        "request_id": result.request_id, "before_image_id": 41, "after_image_id": 42, "model_id": 11,
    })
    for response in (checked, replayed):
        assert response.status_code == 410
        assert response.json()["data"] == {"request_id": result.request_id, "error_code": "CHANGE_RESULT_DELETED"}
    foreign = client.get(path, headers=_auth(other.id))
    assert foreign.status_code == 404
    assert checked.headers["Cache-Control"] == foreign.headers["Cache-Control"] == "no-store"


def test_deleting_successful_retry_retires_failed_attempts_and_all_merged_numbers(deletion_env):
    db, client, _ = deletion_env
    owner, = _create_users(db, 1)
    original = _comparison(owner.id, None, status="FAILED")
    failed_retry = _comparison(owner.id, None, status="FAILED")
    completed_retry = _comparison(owner.id, None)
    merged = _comparison(owner.id, None, status="FAILED")
    independent = _comparison(owner.id, None)
    db.add_all([original, failed_retry, completed_retry, merged, independent])
    db.flush()
    merged.phase = "MERGED"
    merged.error_data = {"merged_into": completed_retry.id}
    for request, result, parent in (
        (original, original, None), (failed_retry, failed_retry, original),
        (completed_retry, completed_retry, failed_retry), (merged, completed_retry, None),
        (independent, independent, None),
    ):
        db.add(ChangeRequest(
            user_id=owner.id, request_id=request.request_id, request_fingerprint="a" * 64,
            change_result_id=result.id, retry_of_request_id=parent.request_id if parent is not None else None,
        ))
    unaccepted_retry_ids = [str(uuid4()), str(uuid4())]
    for request_id, digest in zip(unaccepted_retry_ids, ("b" * 64, None)):
        db.add(ChangeRequest(
            user_id=owner.id, request_id=request_id, request_fingerprint="a" * 64,
            retry_of_request_id=failed_retry.request_id, unaccepted_inputs_sha256=digest,
        ))
    db.commit()

    headers = _auth(owner.id)
    preview = client.post(f"{COMPARISON_HISTORY}/delete-preview", headers=headers,
                          json={"result_ids": [completed_retry.id]})
    deleted = client.post(f"{COMPARISON_HISTORY}/delete-confirm", headers=headers, json={
        "confirmation_token": preview.json()["data"]["confirmation_token"],
    })
    assert deleted.json()["data"]["deleted_ids"] == [completed_retry.id]

    for request in (original, failed_retry, completed_retry, merged):
        path = f"/api/change-results/{request.request_id}"
        replay = client.post("/api/change-results", headers=headers, json={
            "request_id": request.request_id, "before_image_id": 41, "after_image_id": 42, "model_id": 11,
        })
        assert replay.status_code == 410
        assert client.get(path, headers=headers).json()["data"]["error_code"] == "CHANGE_RESULT_DELETED"
    for request_id in unaccepted_retry_ids:
        checked = client.get(f"/api/change-results/{request_id}", headers=headers)
        assert checked.status_code == 410
        assert checked.json()["data"]["error_code"] == "CHANGE_RESULT_DELETED"

    retry = client.post(f"/api/change-results/{failed_retry.request_id}/retry", headers=headers,
                        json={"request_id": completed_retry.request_id})
    assert retry.status_code == 410
    assert retry.json()["data"]["request_id"] == completed_retry.request_id
    new_number = str(uuid4())
    retry = client.post(f"/api/change-results/{original.request_id}/retry", headers=headers,
                        json={"request_id": new_number})
    assert retry.status_code == 410
    assert retry.json()["data"]["request_id"] == new_number

    assert db.scalars(select(ChangeResult.id).where(ChangeResult.user_id == owner.id)).all() == [independent.id]


async def _recover_history_cleanup():
    engine = create_async_engine(os.environ["DATABASE_URL"], poolclass=NullPool)
    try:
        await recovery.recover_cleanup_operations(async_sessionmaker(engine))
    finally:
        await engine.dispose()


def _await_lock(db, blocker, waiter):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        db.execute(text("SELECT pg_stat_clear_snapshot()"))
        blocked = db.scalar(text("""
            SELECT pid FROM pg_stat_activity
            WHERE datname = current_database() AND :blocker = ANY (pg_blocking_pids(pid))
        """), {"blocker": blocker})
        if blocked is not None:
            return blocked
        assert not waiter.done(), "并行事务应等待持锁事务"
        time.sleep(0.02)
    pytest.fail("未在 PostgreSQL 中观察到预期的阻塞关系")


def _install_deletion_trigger(db, result_id, action, *, deferred=False):
    name = "history_delete_" + uuid4().hex
    db.execute(text(f"""
        CREATE FUNCTION {name}() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            {action};
            RETURN OLD;
        END;
        $$
    """))
    timing = ("CONSTRAINT TRIGGER", "AFTER", "DEFERRABLE INITIALLY DEFERRED") if deferred else ("TRIGGER", "BEFORE", "")
    db.execute(text(f"""
        CREATE {timing[0]} {name} {timing[1]} DELETE ON classification_results
        {timing[2]} FOR EACH ROW WHEN (OLD.id = '{result_id}') EXECUTE FUNCTION {name}()
    """))
    db.commit()
    db.info.setdefault("history_test_triggers", []).append(name)


@pytest.mark.parametrize("reference_first", [True, False], ids=["reference-first", "deletion-first"])
@pytest.mark.parametrize("staged_reference", [True, False], ids=["staged-input", "foreign-key"])
def test_reference_and_deletion_serialize_in_postgres(deletion_env, reference_first, staged_reference):
    db, client, _ = deletion_env
    owner, = _create_users(db, 1)
    result = _identification(owner.id)
    db.add(result)
    db.commit()
    confirmation = _preview_confirmation(client, owner.id, result.id)
    request_id = str(uuid4())
    submitted = {
        "before_image_id": None, "after_image_id": None, "model_id": 1,
        "model": {"version_id": 1},
    }
    if staged_reference:
        submitted["before"] = {"result_id": result.id}
    claim_begun = Event()
    release_claim = Event()
    claim_pid = []

    async def claim():
        engine = create_async_engine(os.environ["DATABASE_URL"], poolclass=NullPool)
        try:
            async with AsyncSession(engine, expire_on_commit=False) as other:
                claim_pid.append(await other.scalar(text("SELECT pg_backend_pid()")))
                if not reference_first:
                    claim_begun.set()
                await claim_submission(
                    other, request_id=request_id, request_fingerprint="a" * 64, preparation_key="b" * 64,
                    submitted_inputs=submitted, user_id=owner.id, owner="registry-test", now=datetime.now(timezone.utc),
                    before_result_id=None if staged_reference else result.id,
                )
                if reference_first:
                    claim_begun.set()
                    assert await asyncio.to_thread(release_claim.wait, 10)
                await other.commit()
        finally:
            await engine.dispose()

    def confirm():
        return client.post(f"{IDENTIFICATION_HISTORY}/delete-confirm", headers=_auth(owner.id), json=confirmation)

    with ThreadPoolExecutor(max_workers=2) as pool:
        if reference_first:
            reference = pool.submit(asyncio.run, claim())
            try:
                assert claim_begun.wait(10)
                deletion = pool.submit(confirm)
                _await_lock(db, claim_pid[0], deletion)
            finally:
                release_claim.set()
            reference.result(timeout=10)
            response = deletion.result(timeout=10)
            assert response.status_code == 409
            change_id = db.scalar(text("SELECT id FROM change_results WHERE request_id = :id"), {"id": request_id})
            preview = response.json()["data"]["preview"]
            assert preview["deletable_ids"] == []
            assert preview["confirmation_token"] is None
            assert preview["excluded"] == [{
                "result_id": result.id, "reason": "REFERENCED",
                "references": [{"result_id": change_id, "before_image_name": None, "after_image_name": None}],
            }]
        else:
            lock_key = int(uuid4().hex[:14], 16)
            _install_deletion_trigger(db, result.id, f"PERFORM pg_advisory_xact_lock({lock_key})")
            try:
                blocker = db.scalar(text("SELECT pg_backend_pid()"))
                db.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": lock_key})
                deletion = pool.submit(confirm)
                deletion_pid = _await_lock(db, blocker, deletion)
                reference = pool.submit(asyncio.run, claim())
                assert claim_begun.wait(10)
                assert _await_lock(db, deletion_pid, reference) == claim_pid[0]
            finally:
                db.commit()
            response = deletion.result(timeout=10)
            assert response.status_code == 200
            assert response.json()["data"] == {"deleted_ids": [result.id], "skipped": []}
            with pytest.raises(change_crud.ClassificationSourceUnavailable, match="识别结果已不可用"):
                reference.result(timeout=10)
            assert db.scalar(text("SELECT id FROM change_results WHERE request_id = :id"), {"id": request_id}) is None


@pytest.mark.parametrize("history_path", [IDENTIFICATION_HISTORY, COMPARISON_HISTORY])
def test_confirmation_rechecks_session_after_waiting_for_account_lock(deletion_env, history_path):
    db, client, _ = deletion_env
    owner, = _create_users(db, 1)
    row = _identification(owner.id) if history_path == IDENTIFICATION_HISTORY else _comparison(owner.id, None)
    db.add(row)
    db.commit()
    result_ids = {"result_ids": [row.id]}
    old_headers = _auth(owner.id)
    preview = client.post(f"{history_path}/delete-preview", headers=old_headers, json=result_ids).json()["data"]
    assert preview["deletable_ids"] == [row.id]
    payload = {"confirmation_token": preview["confirmation_token"]}

    with ThreadPoolExecutor(max_workers=1) as pool:
        blocker = db.scalar(text("SELECT pg_backend_pid()"))
        db.execute(text("UPDATE user_info SET token_version=token_version+1 WHERE id=:id"), {"id": owner.id})
        pending = pool.submit(client.post, f"{history_path}/delete-confirm", headers=old_headers, json=payload)
        try:
            _await_lock(db, blocker, pending)
        finally:
            db.commit()
        response = pending.result(timeout=10)

    assert response.status_code == 401, response.text
    fresh_headers = {"Authorization": f"Bearer {create_access_token(owner.id, 1)}"}
    fresh = client.post(f"{history_path}/delete-preview", headers=fresh_headers, json=result_ids).json()["data"]
    assert fresh["deletable_ids"] == [row.id]


def test_deferred_commit_failure_preserves_rows_references_and_files(deletion_env):
    db, client, root = deletion_env
    owner, = _create_users(db, 1)
    results = [_identification(owner.id) for _ in range(2)]
    files = {}
    for result in results:
        directory = root / result.id
        directory.mkdir(parents=True)
        for name in ("classes.tif", "valid_mask.tif"):
            path = directory / name
            files[path] = f"{result.id}-{name}".encode()
            path.write_bytes(files[path])
        result.classes_path = str(directory / "classes.tif")
        result.valid_mask_path = str(directory / "valid_mask.tif")
    db.add_all(results)
    db.flush()
    reference = _comparison(owner.id, results[0].id, status="FAILED")
    db.add(reference)
    db.commit()
    confirmation = _preview_confirmation(client, owner.id, *(result.id for result in results))
    _install_deletion_trigger(db, results[1].id, "RAISE EXCEPTION '按测试要求在提交前失败'", deferred=True)

    response = client.post(f"{IDENTIFICATION_HISTORY}/delete-confirm", headers=_auth(owner.id), json=confirmation)

    assert response.status_code == 500
    assert response.json()["data"]["error_code"] == "INTERNAL_ERROR"
    assert response.json()["data"]["trace_id"]
    assert {path: path.read_bytes() for path in files} == files
    assert not list(cleanup.OPERATION_DIR.glob("*.json"))
    asyncio.run(_recover_history_cleanup())
    for result in results:
        assert client.get(f"{IDENTIFICATION_HISTORY}/{result.id}", headers=_auth(owner.id)).status_code == 200
    db.refresh(reference)
    assert reference.before_result_id == results[0].id


@pytest.mark.parametrize("driver_error", [False, True], ids=["deferred-recovery", "immediate-recheck"])
def test_identification_cleanup_checks_lost_commit_receipt_before_removing_files(deletion_env, monkeypatch, driver_error):
    db, client, root = deletion_env
    owner, = _create_users(db, 1)
    result = _identification(owner.id)
    db.add(result)
    db.commit()
    directory = root / result.id
    directory.mkdir(parents=True)
    result_file = directory / "classes.tif"
    result_file.write_bytes(b"old result")
    confirmation = _preview_confirmation(client, owner.id, result.id)
    commit = AsyncSession.commit

    async def lose_commit_receipt(session):
        await commit(session)
        assert result_file.read_bytes() == b"old result"
        if driver_error:
            error = ConnectionDoesNotExistError("模拟提交已成功但数据库驱动连接断开")
            raise DBAPIError(None, None, error, connection_invalidated=True)
        raise OSError("模拟删除事务提交回执丢失")

    with monkeypatch.context() as lost_receipt:
        lost_receipt.setattr(AsyncSession, "commit", lose_commit_receipt)
        if driver_error:
            response = client.post(f"{IDENTIFICATION_HISTORY}/delete-confirm", headers=_auth(owner.id), json=confirmation)
            assert response.status_code == 500
            assert response.json()["data"]["error_code"] == "INTERNAL_ERROR"
            assert response.json()["data"]["trace_id"]
        else:
            with pytest.raises(OSError, match="模拟删除事务提交回执丢失"):
                client.post(f"{IDENTIFICATION_HISTORY}/delete-confirm", headers=_auth(owner.id), json=confirmation)

    assert client.get(f"{IDENTIFICATION_HISTORY}/{result.id}", headers=_auth(owner.id)).status_code == 404
    checked = client.post(f"{IDENTIFICATION_HISTORY}/delete-preview", headers=_auth(owner.id),
                          json={"result_ids": [result.id]}).json()["data"]
    assert checked["deletable_ids"] == [] and checked["excluded"][0]["reason"] == "NOT_AVAILABLE"
    if driver_error:
        assert not directory.exists()
        assert not list(cleanup.OPERATION_DIR.glob("*.json"))
        return
    assert result_file.read_bytes() == b"old result"
    assert len(list(cleanup.OPERATION_DIR.glob("*.json"))) == 1
    db.delete(owner)
    db.commit()
    asyncio.run(_recover_history_cleanup())
    asyncio.run(_recover_history_cleanup())
    assert not directory.exists()
    assert not list(cleanup.OPERATION_DIR.glob("*.json"))


def test_startup_retries_occupied_history_files_without_removing_new_or_foreign_results(inference_env, monkeypatch):
    env = inference_env
    owner_id = env.user.id
    images = pair(env)
    binary_request = {**images, "model_id": register_binary(env)["model_id"]}
    binary_id = submit(env, binary_request)["task_id"]
    assert asyncio.run(consumer(env, BinaryContainers()).run_once())

    def comparison(user_id):
        row = _comparison(user_id, None)
        row.before_image_id = images["before_image_id"]
        row.after_image_id = images["after_image_id"]
        return row

    identification = _identification(owner_id)
    old_comparison = comparison(owner_id)
    foreign_user = _new_user()

    async def seed():
        async with env.sessions.begin() as db:
            db.add_all([identification, old_comparison, foreign_user])
            await db.flush()
            foreign_result = _comparison(foreign_user.id, None)
            db.add(foreign_result)
        return foreign_result.id

    foreign_id = asyncio.run(seed())
    artifact_root = env.binary_root.parent
    snapshot_root = env.root / "snapshots"
    monkeypatch.setenv("CHANGE_INPUT_SNAPSHOT_DIR", str(snapshot_root))
    result_root = env.root / "results"

    def write_files(root, result_id, *names):
        directory = root / str(result_id)
        directory.mkdir(parents=True)
        for name in names:
            (directory / name).write_bytes(str(result_id).encode())
        return directory

    old_directories = {
        write_files(result_root, identification.id, "classes.tif", "valid_mask.tif"),
        write_files(artifact_root, old_comparison.id, "transition.tif"),
        write_files(snapshot_root, old_comparison.id, "before.tif"),
        env.binary_root / binary_id,
    }
    foreign_directory = write_files(artifact_root, foreign_id, "transition.tif")
    unlink = Path.unlink

    def remove_while_open(path, *args, **kwargs):
        if path.parent in old_directories:
            raise PermissionError("模拟历史成果仍在使用")
        return unlink(path, *args, **kwargs)

    def preview(history, *result_ids):
        response = env.client.post(f"{history}/delete-preview", json={"result_ids": list(result_ids)})
        assert response.status_code == 200, response.text
        assert response.json()["message"] == "已列出可删除的记录，尚未删除任何记录"
        return response.json()["data"]

    owned_ids = [old_comparison.id, f"binary:{binary_id}"]
    comparison_plan = preview(COMPARISON_HISTORY, *owned_ids, foreign_id)
    assert comparison_plan["deletable_ids"] == owned_ids
    assert comparison_plan["excluded"] == [{"result_id": foreign_id, "reason": "NOT_AVAILABLE", "references": []}]
    env.user.id = foreign_user.id
    assert preview(COMPARISON_HISTORY, *owned_ids, foreign_id)["deletable_ids"] == [foreign_id]
    env.user.id = owner_id
    identification_plan = preview(IDENTIFICATION_HISTORY, identification.id)

    with monkeypatch.context() as occupied:
        occupied.setattr(Path, "unlink", remove_while_open)
        for history, plan in ((COMPARISON_HISTORY, comparison_plan), (IDENTIFICATION_HISTORY, identification_plan)):
            response = env.client.post(f"{history}/delete-confirm", json={"confirmation_token": plan["confirmation_token"]})
            assert response.status_code == 200, response.text
            assert response.json()["message"] == "删除请求已处理，请核对删除结果"
            assert response.json()["data"] == {"deleted_ids": plan["deletable_ids"], "skipped": []}

    assert len(list(cleanup.OPERATION_DIR.glob("*.json"))) == 2
    assert all(path.is_dir() for path in old_directories)

    new_identification = _identification(owner_id)
    new_identification.identity_sha256 = identification.identity_sha256
    new_comparison = comparison(owner_id)

    async def regenerate():
        async with env.sessions.begin() as db:
            db.add_all([new_identification, new_comparison])

    asyncio.run(regenerate())
    new_identification_directory = write_files(result_root, new_identification.id, "classes.tif", "valid_mask.tif")
    new_comparison_directory = write_files(artifact_root, new_comparison.id, "transition.tif")
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT current_schema()")
        schema = cursor.fetchone()[0]
    recover_in_fresh_process(env.root, schema)
    assert not any(path.exists() for path in old_directories)
    assert (result_root / ".locks" / f"{identification.id}.lock").is_file()
    assert not list(cleanup.OPERATION_DIR.glob("*.json"))
    for directory, result_id in ((foreign_directory, foreign_id), (new_comparison_directory, new_comparison.id),
                                 (new_identification_directory, new_identification.id)):
        assert {path.read_bytes() for path in directory.iterdir()} == {str(result_id).encode()}


def test_identification_deletes_only_confirmed_owned_candidates_still_unused(deletion_env):
    db, client, _ = deletion_env
    owner, other = _create_users(db, 2)
    chosen = [_identification(owner.id) for _ in range(5)]
    foreign = _identification(other.id)
    db.add_all([*chosen, foreign])
    db.flush()
    references = [_comparison(owner.id, result.id) for result in chosen[:2]]
    db.add_all(references)
    db.commit()

    owner_headers = _auth(owner.id)
    other_headers = _auth(other.id)
    chosen_ids = [result.id for result in chosen]
    assert {item["result_id"] for item in client.get(
        IDENTIFICATION_HISTORY, headers=owner_headers,
    ).json()["data"]["items"]} == set(chosen_ids)
    assert {item["result_id"] for item in client.get(
        IDENTIFICATION_HISTORY, headers=other_headers,
    ).json()["data"]["items"]} == {foreign.id}

    preview = client.post(f"{IDENTIFICATION_HISTORY}/delete-preview", headers=owner_headers,
                          json={"result_ids": [*chosen_ids, foreign.id]})
    assert preview.status_code == 200
    plan = preview.json()["data"]
    assert plan["deletable_ids"] == chosen_ids[2:]
    assert plan["excluded"] == [
        {"result_id": result.id, "reason": "REFERENCED", "references": [
            {"result_id": reference.id, "before_image_name": "前期影像", "after_image_name": "后期影像"},
        ]} for result, reference in zip(chosen[:2], references)
    ] + [{"result_id": foreign.id, "reason": "NOT_AVAILABLE", "references": []}]
    unavailable = client.post(f"{IDENTIFICATION_HISTORY}/delete-preview", headers=owner_headers,
                              json={"result_ids": chosen_ids[:2]}).json()["data"]
    assert unavailable["deletable_ids"] == []
    assert unavailable["confirmation_token"] is None

    confirmation = {"confirmation_token": plan["confirmation_token"]}
    for path, headers in [(IDENTIFICATION_HISTORY, other_headers), (COMPARISON_HISTORY, owner_headers)]:
        assert client.post(f"{path}/delete-confirm", headers=headers, json=confirmation).status_code == 422
    assert client.get(IDENTIFICATION_HISTORY, headers={
        "Authorization": f"Bearer {plan['confirmation_token']}",
    }).status_code == 401
    assert client.post(f"{IDENTIFICATION_HISTORY}/delete-confirm", headers=owner_headers, json={
        "confirmation_token": create_access_token(owner.id),
    }).status_code == 422

    db.delete(references[0])
    late_reference = _comparison(owner.id, chosen[2].id)
    db.add(late_reference)
    db.commit()
    changed = client.post(f"{IDENTIFICATION_HISTORY}/delete-confirm", headers=owner_headers, json=confirmation)
    assert changed.status_code == 409
    fresh = changed.json()["data"]["preview"]
    assert fresh["deletable_ids"] == [chosen_ids[0], *chosen_ids[3:]]
    assert fresh["excluded"][1]["references"][0]["result_id"] == late_reference.id
    assert client.get(f"{IDENTIFICATION_HISTORY}/{chosen_ids[3]}", headers=owner_headers).status_code == 200
    only_unchanged = client.post(f"{IDENTIFICATION_HISTORY}/delete-preview", headers=owner_headers,
                                 json={"result_ids": chosen_ids[3:]}).json()["data"]
    confirmed = client.post(f"{IDENTIFICATION_HISTORY}/delete-confirm", headers=owner_headers,
                            json={"confirmation_token": only_unchanged["confirmation_token"]})
    assert confirmed.status_code == 200
    assert confirmed.json()["data"] == {"deleted_ids": chosen_ids[3:], "skipped": []}
    assert {item["result_id"] for item in client.get(
        IDENTIFICATION_HISTORY, headers=owner_headers,
    ).json()["data"]["items"]} == set(chosen_ids[:3])
    assert client.get(f"{IDENTIFICATION_HISTORY}/{foreign.id}", headers=other_headers).status_code == 200
