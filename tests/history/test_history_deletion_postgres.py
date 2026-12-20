import asyncio
import os
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, delete, text
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine
from sqlalchemy.orm import Session
from sqlalchemy.pool import NullPool

from config.db_config import async_engine
from crud.change import results as change_crud
from services.change.submissions import claim_submission
from models.change_results import ChangeResult
from models.classification_results import ClassificationResult
from models.users import User
from router.identification import results as identification_results
from router.change import routes as change_results
from router.history import routes as history
from services.history import deletion
from utils.web.exception_handler import register_exception_handlers
from utils.security.jwt_utils import create_access_token
from tests.support.postgres import POSTGRES_MARKS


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
    monkeypatch.setattr(deletion, "IDENTIFICATION_STORAGE_ROOT", root)
    monkeypatch.setenv("CHANGE_RESULT_ARTIFACT_DIR", str(tmp_path / "artifacts"))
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
            assert response.status_code == 200
            change_id = db.scalar(text("SELECT id FROM change_results WHERE request_id = :id"), {"id": request_id})
            assert response.json()["data"] == {"deleted_ids": [], "skipped": [{
                "result_id": result.id, "reason": "REFERENCED",
                "references": [{"result_id": change_id, "before_image_name": None, "after_image_name": None}],
            }]}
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
    assert response.json()["data"] is None
    assert {path: path.read_bytes() for path in files} == files
    for result in results:
        assert client.get(f"{IDENTIFICATION_HISTORY}/{result.id}", headers=_auth(owner.id)).status_code == 200
    db.refresh(reference)
    assert reference.before_result_id == results[0].id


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
    confirmed = client.post(f"{IDENTIFICATION_HISTORY}/delete-confirm", headers=owner_headers, json=confirmation)
    assert confirmed.status_code == 200
    assert confirmed.json()["data"] == {
        "deleted_ids": chosen_ids[3:],
        "skipped": [{"result_id": chosen_ids[2], "reason": "REFERENCED", "references": [
            {"result_id": late_reference.id, "before_image_name": "前期影像", "after_image_name": "后期影像"},
        ]}],
    }
    assert {item["result_id"] for item in client.get(
        IDENTIFICATION_HISTORY, headers=owner_headers,
    ).json()["data"]["items"]} == set(chosen_ids[:3])
    assert client.get(f"{IDENTIFICATION_HISTORY}/{foreign.id}", headers=other_headers).status_code == 200
