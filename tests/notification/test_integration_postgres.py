"""Exercise notification contracts through authenticated HTTP and the model Worker."""

import asyncio
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from hashlib import sha256
import os
from pathlib import Path
from typing import Callable
from uuid import uuid4

from fastapi.testclient import TestClient
import pytest
from sqlalchemy import event, select, text
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool
from sqlalchemy.schema import CreateSchema, DropSchema

from tests.support.accounts import PASSWORD, authorization, confirm_account_closure, login
from tests.support.model_package_fixtures import package_bytes, valid_manifest
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS
NOTIFICATIONS = "/api/notifications"
EMPTY_COUNTS = dict(success=0, failed=0, partial=0, cancelled=0, stopped=0)
PHONES = ("13900000167", "13900000267", "13900000367")


@dataclass
class Acceptance:
    client: TestClient
    sessions: async_sessionmaker
    people: tuple
    directory: Path
    statements: list[str]


def data(response, status=200):
    assert response.status_code == status, response.text
    return response.json()["data"]


@pytest.fixture
def acceptance(monkeypatch, tmp_path):
    from config.db_config import get_db
    from main import app
    from models.Base import Base
    from models.users import User
    from services.image import upload_sessions
    from services.resource import cleanup
    from utils.security.passwords import get_password_hash

    monkeypatch.setenv("MODEL_ASSET_DIR", str(tmp_path / "models"))
    monkeypatch.setattr(cleanup, "OPERATION_DIR", tmp_path / "operations")
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "uploads")
    schema = "ticket67_accept_" + uuid4().hex
    engine = create_async_engine(
        os.environ["DATABASE_URL"], poolclass=NullPool,
        connect_args={"server_settings": {"search_path": f"{schema}, public"}},
    )
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def prepare():
        async with engine.begin() as connection:
            await connection.execute(CreateSchema(schema))
            await connection.run_sync(Base.metadata.create_all, checkfirst=False)
        password_hash = get_password_hash(PASSWORD)
        async with sessions.begin() as db:
            db.add_all([
                User(username=name, phone=phone, password=password_hash, is_admin=True)
                for name, phone in zip(("甲", "乙", "丙"), PHONES, strict=True)
            ])

    async def get_session():
        async with sessions() as db:
            yield db

    async def cleanup_schema():
        try:
            async with engine.begin() as connection:
                await connection.execute(DropSchema(schema, cascade=True, if_exists=True))
        finally:
            await engine.dispose()

    statements: list[str] = []

    @event.listens_for(engine.sync_engine, "before_cursor_execute")
    def capture_statement(_connection, _cursor, statement, *_):
        statements.append(statement)

    try:
        asyncio.run(prepare())
        monkeypatch.setitem(app.dependency_overrides, get_db, get_session)
        # The outer verifier owns application startup and database migration.
        client = TestClient(app, client=("127.0.0.1", 50000))
        try:
            people = tuple(login(client, phone) for phone in PHONES)
            yield Acceptance(client, sessions, people, tmp_path, statements)
        finally:
            client.close()
    finally:
        asyncio.run(cleanup_schema())


class ValidationRuntime:
    """Replace container I/O while keeping Worker transitions and transactions."""

    def __init__(self, *, fail=False, during_validate: Callable[[], None] | None = None):
        self.fail = fail
        self.during_validate = during_validate

    def prepare(self, _manifest, _dependency_sha256, _pinned_digest):
        return "sha256:" + "a" * 64, "test runtime ready"

    def validate(self, _manifest, _image_digest, _workspace, _name, *, on_output_check_started):
        from model_worker.runtime import RuntimeFailure

        if self.during_validate:
            self.during_validate()
        if self.fail:
            raise RuntimeFailure("TIMEOUT", "模型验证超时", "private stack /internal/model.pth")
        return {"valid_pixels": 62, "inputs": 1}, "test runtime validated"

    def cleanup(self, _name):
        pass


def make_worker(acceptance, runtime):
    from model_worker.worker import BuildWorker
    from services.model.storage import LocalModelAssetStore

    return BuildWorker(
        acceptance.sessions, LocalModelAssetStore(acceptance.directory / "models"),
        runtime, acceptance.directory / "jobs",
    )


def upload(client, headers, *, name=None, model_id=None, version="1.0.0"):
    fields = {"model_name": name} if model_id is None else {"model_id": str(model_id)}
    archive = package_bytes(valid_manifest(version=version))
    return data(client.post(
        "/api/models/upload", headers=headers, data=fields,
        files={"file": ("model.zip", archive, "application/zip")},
    ))


def messages(client, headers, *, limit=20, before_id=None):
    params = {"limit": limit}
    if before_id is not None:
        params["before_id"] = before_id
    return data(client.get(NOTIFICATIONS, headers=headers, params=params))


def unread(client, headers):
    return data(client.get(f"{NOTIFICATIONS}/unread", headers=headers))


def reminders(client, headers, mode="offline"):
    return data(client.post(f"{NOTIFICATIONS}/reminders", headers=headers, json={"mode": mode}))


def execute_sql(acceptance, statement, **parameters):
    async def execute():
        async with acceptance.sessions.begin() as db:
            result = await db.execute(text(statement), parameters)
            if result.returns_rows:
                return result.scalar_one()

    return asyncio.run(execute())


@pytest.mark.parametrize("asset_missing", [False, True], ids=["timeout", "asset-missing"])
def test_same_model_failed_upload_and_successful_revalidation_notify_only_the_initiators(acceptance, asset_missing):
    from models.system_models import ModelBuildAttempt, SystemModelVersion
    from services.model.builds import fail_build

    client = acceptance.client
    first, second, observer = map(authorization, acceptance.people)
    received = upload(client, first, name="同一版本发起人对账")
    model_path = f'/api/models/{received["model_id"]}'
    version_path = f'{model_path}/versions/{received["version_id"]}'
    assert client.get(version_path, headers=observer).status_code == 200
    if asset_missing:
        namespace, = (acceptance.directory / "models").iterdir()
        asset = namespace / sha256(b"fixture-weight").hexdigest()
        asset.unlink()
    assert asyncio.run(make_worker(acceptance, ValidationRuntime(fail=not asset_missing)).run_once())
    failed = data(client.get(version_path + "/diagnostics", headers=observer))
    if asset_missing:
        assert failed["status"] == "BUILD_FAILED"
        assert failed["attempts"][0]["failure"]["code"] == "ASSET_MISSING"
        asset.write_bytes(b"fixture-weight")
    else:
        assert failed["status"] == "VALIDATION_FAILED"
        assert "private stack" in failed["attempts"][0]["logs"]

    async def repeat_failure():
        async with acceptance.sessions() as db:
            version = await db.get(SystemModelVersion, received["version_id"])
            attempt = (await db.scalars(
                select(ModelBuildAttempt).where(ModelBuildAttempt.version_id == version.id),
            )).one()
            await fail_build(
                db, version, attempt, code="TIMEOUT", message="模型验证超时",
                logs="重复失败回写", cleaned=True,
            )

    asyncio.run(repeat_failure())
    data(client.post(version_path + "/retry", headers=second))
    assert client.post(version_path + "/retry", headers=observer).status_code == 409
    worker = make_worker(acceptance, ValidationRuntime())
    assert asyncio.run(worker.run_once())
    asyncio.run(worker.recover())
    assert not asyncio.run(worker.run_once())
    succeeded = data(client.get(version_path + "/diagnostics", headers=observer))
    assert succeeded["status"] == "AVAILABLE"
    assert succeeded["identity"] == failed["identity"]
    assert len(succeeded["attempts"]) == 2
    assert data(client.get(model_path + "/versions", headers=observer))["production_version_id"] is None

    (original,) = messages(client, first)["items"]
    (revalidated,) = messages(client, second)["items"]
    assert original["outcome"] == "failed"
    assert ("模型文件缺失" if asset_missing else "模型验证超时") in original["reason"]
    assert "private stack" not in str(original)
    assert str(acceptance.directory) not in str(original)
    assert revalidated["outcome"] == "success"
    assert "尚未启用" in revalidated["title"]
    assert messages(client, observer)["items"] == []
    assert [unread(client, auth)["unread_count"] for auth in (first, second, observer)] == [1, 1, 0]
    assert messages(client, first, limit=1, before_id=original["id"])["items"] == []
    assert messages(client, first)["items"] == [original]
    open_original = f'{NOTIFICATIONS}/{original["id"]}/open'
    assert client.post(open_original, headers=second).status_code == 404
    assert client.post(f'{NOTIFICATIONS}/{original["id"]}/read', headers=observer).status_code == 404
    opened = data(client.post(open_original, headers=first))
    assert opened["item"]["outcome"] == "failed"
    assert opened["target"] == {
        "status": "available", "model_id": received["model_id"], "version_id": received["version_id"],
    }
    assert data(client.get(model_path + "/versions", headers=observer))["production_version_id"] is None

    data(client.delete(model_path, headers=observer))
    opened_after_delete = data(client.post(open_original, headers=first))
    assert opened_after_delete["target"] == {"status": "deleted", "model_id": None, "version_id": None}
    assert opened_after_delete["item"]["title"] == original["title"]
    assert opened_after_delete["item"]["reason"] == original["reason"]
    assert messages(client, observer)["items"] == []


def test_deleted_initiator_does_not_block_shared_validation_or_next_queue_item(acceptance):
    client = acceptance.client
    first, second, observer = map(authorization, acceptance.people)
    received = upload(client, first, name="注销发起人验证")
    assert asyncio.run(make_worker(acceptance, ValidationRuntime()).run_once())
    assert unread(client, first)["unread_count"] == 1
    appended = upload(client, first, model_id=received["model_id"], version="1.0.1")
    next_model = upload(client, second, name="注销后的队列下一项")

    def close_initiator():
        data(confirm_account_closure(client, headers=first))
        assert client.get(f"{NOTIFICATIONS}/unread", headers=first).status_code == 401

    worker = make_worker(acceptance, ValidationRuntime(during_validate=close_initiator))
    assert asyncio.run(worker.run_once())
    assert asyncio.run(make_worker(acceptance, ValidationRuntime()).run_once())
    for receipt in (appended, next_model):
        path = f'/api/models/{receipt["model_id"]}/versions/{receipt["version_id"]}'
        assert data(client.get(path + "/diagnostics", headers=observer))["status"] == "AVAILABLE"
    assert unread(client, second)["unread_count"] == 1
    assert unread(client, observer)["unread_count"] == 0
    owner = acceptance.people[0]["userInfo"]["id"]
    assert execute_sql(acceptance, """
        SELECT count(*) FROM notification_operations WHERE initiator_id = :owner
    """, owner=owner) == 0


def test_worker_recovers_a_missing_registration_from_the_durable_model_acceptance(acceptance, caplog):
    client = acceptance.client
    first, second, _ = map(authorization, acceptance.people)
    received = upload(client, first, name="缺登记验收")
    operation_id = execute_sql(acceptance, """
        SELECT operation_id FROM model_validation_operations WHERE version_id = :version
    """, version=received["version_id"])
    execute_sql(acceptance, """
        DELETE FROM notification_operations WHERE operation_type = 'model_validation' AND operation_id = :operation
    """, operation=operation_id)

    worker = make_worker(acceptance, ValidationRuntime())
    with caplog.at_level("INFO"):
        assert asyncio.run(worker.run_once())
        asyncio.run(worker.recover())
        asyncio.run(worker.recover())
    assert str(operation_id) in caplog.text
    (message,) = messages(client, first)["items"]
    assert message["outcome"] == "success"
    assert messages(client, second)["items"] == []
    assert execute_sql(acceptance, """
        SELECT count(*) FROM notification_operations WHERE operation_type = 'model_validation'
          AND operation_id = :operation AND initiator_id = :owner AND outcome = 'success'
    """, operation=operation_id, owner=acceptance.people[0]["userInfo"]["id"]) == 1


async def seed_results(acceptance, outcomes, *, target_id=None, expiry=None):
    from models.users import User
    from services.notifications.operations import finish_operation, register_operation

    async with acceptance.sessions.begin() as db:
        owner = await db.scalar(select(User.id).where(User.phone == PHONES[0]))
        assert owner is not None
        for index, outcome in enumerate(outcomes, 1):
            operation_id = await register_operation(db, operation_type="model_validation", initiator_id=owner)
            assert await finish_operation(
                db, operation_type="model_validation", operation_id=operation_id, outcome=outcome,
                title=f"隔离样本 {index}", reason="仅用于验收", target_id=target_id,
                target_expires_at=expiry,
            )


def test_offline_results_are_claimed_once_across_pages_and_login(acceptance):
    client = acceptance.client
    first, second, _ = map(authorization, acceptance.people)
    outcomes = ["success"] * 10 + ["failed"] * 2 + ["partial"] + ["cancelled"] * 2 + ["stopped"]
    asyncio.run(seed_results(acceptance, outcomes))
    page = messages(client, first, limit=8)
    next_page = messages(client, first, limit=8, before_id=page["next_before_id"])
    ids = [item["id"] for result in (page, next_page) for item in result["items"]]
    assert ids == sorted(set(ids), reverse=True)
    assert len(ids) == 16
    assert next_page["next_before_id"] is None

    with ThreadPoolExecutor(max_workers=2) as pages:
        claims = list(pages.map(lambda _: reminders(client, first), range(2)))
    assert sorted(sum(claim["counts"].values()) for claim in claims) == [0, 16]
    assert next(claim["counts"] for claim in claims if sum(claim["counts"].values())) == dict(Counter(outcomes))
    assert all(claim["items"] == [] for claim in claims)
    assert reminders(client, second)["counts"] == EMPTY_COUNTS
    first = authorization(login(client, PHONES[0]))
    assert reminders(client, first)["counts"] == EMPTY_COUNTS
    asyncio.run(seed_results(acceptance, ["failed"]))
    assert reminders(client, first)["counts"] == {**EMPTY_COUNTS, "failed": 1}
    asyncio.run(seed_results(acceptance, ["success"]))
    online = reminders(client, first, "online")
    assert [item["outcome"] for item in online["items"]] == ["success"]
    assert reminders(client, first)["counts"] == EMPTY_COUNTS
    assert unread(client, first)["unread_count"] == 18


def test_unread_poll_and_20_or_100_item_pages_have_constant_sql_cost(acceptance):
    client = acceptance.client
    first, second, _ = map(authorization, acceptance.people)
    assert client.get(NOTIFICATIONS).status_code == 401
    assert client.get(f"{NOTIFICATIONS}/unread").status_code == 401
    asyncio.run(seed_results(acceptance, ["success"] * 100))
    acceptance.statements.clear()
    assert unread(client, first)["unread_count"] == 100
    unread_sql = len(acceptance.statements)
    assert 0 < unread_sql <= 2

    costs = []
    for limit in (20, 100):
        acceptance.statements.clear()
        assert len(messages(client, first, limit=limit)["items"]) == limit
        costs.append(len(acceptance.statements))
    print(f"通知查询 SQL（含鉴权）未读={unread_sql} 列表20={costs[0]} 列表100={costs[1]}")
    assert costs[0] == costs[1]
    assert 0 < costs[0] <= 4
    assert messages(client, second, limit=100)["items"] == []


def test_read_retention_and_clear_confirmation_preserve_unread_messages(acceptance):
    client = acceptance.client
    first, _, _ = map(authorization, acceptance.people)
    asyncio.run(seed_results(acceptance, ["success"] * 4))
    recent, unread_old, read_old, read_again = (item["id"] for item in messages(client, first)["items"])
    assert unread(client, first)["unread_count"] == 4
    reminders(client, first)
    assert unread(client, first)["unread_count"] == 4
    read_path = f"{NOTIFICATIONS}/{read_again}/read"
    assert data(client.post(read_path, headers=first))["unread_count"] == 3
    data(client.post(f"{NOTIFICATIONS}/{read_old}/read", headers=first))

    past = datetime.now(timezone.utc) - timedelta(days=90)
    remember = datetime.now(timezone.utc) - timedelta(days=29)
    execute_sql(acceptance, """
        UPDATE operation_notifications SET created_at = :past
        WHERE id IN (:unread_old, :read_old, :read_again)
    """, past=past, unread_old=unread_old, read_old=read_old, read_again=read_again)
    execute_sql(acceptance, """
        UPDATE operation_notifications SET read_at = :read_at WHERE id = :id
    """, read_at=remember, id=read_again)
    execute_sql(acceptance, """
        UPDATE operation_notifications SET read_at = :read_at WHERE id = :id
    """, read_at=remember - timedelta(days=2), id=read_old)

    current = messages(client, first)["items"]
    assert {item["id"] for item in current} == {recent, read_again, unread_old}
    first_read = next(item["read_at"] for item in current if item["id"] == read_again)
    assert first_read is not None
    read_again_item = data(client.post(f"{NOTIFICATIONS}/{read_again}/open", headers=first))["item"]
    assert read_again_item["read_at"] == first_read
    data(client.post(read_path, headers=first))
    assert execute_sql(acceptance, "SELECT read_at FROM operation_notifications WHERE id = :id", id=read_again) == remember
    assert client.post(f"{NOTIFICATIONS}/{read_old}/open", headers=first).status_code == 404

    preview_url = f"{NOTIFICATIONS}/read"
    preview = data(client.get(preview_url, headers=first))
    assert preview["count"] == 1
    # Abandoning the preview has no effect. A message read after the preview
    # should stay until the account confirms a subsequent preview.
    assert len(messages(client, first)["items"]) == 3
    data(client.post(f"{NOTIFICATIONS}/{recent}/read", headers=first))
    confirmation = data(client.delete(preview_url, params={"before": preview["before"]}, headers=first))
    assert confirmation["deleted_count"] == 1
    assert {item["id"] for item in messages(client, first)["items"]} == {recent, unread_old}
    assert unread(client, first)["unread_count"] == 1
    marked = data(client.post(f"{NOTIFICATIONS}/read-all", headers=first))
    assert marked == {"unread_count": 0, "read_through_id": recent}
    final_preview = data(client.get(preview_url, headers=first))
    assert final_preview["count"] == 2
    assert data(client.delete(preview_url, params={"before": final_preview["before"]}, headers=first))["deleted_count"] == 2
    assert messages(client, first)["items"] == []
    asyncio.run(seed_results(acceptance, ["success"]))
    newest = unread(client, first)
    assert newest["unread_count"] == 1 and newest["latest_id"] > marked["read_through_id"]


def test_visible_inbox_poll_detects_another_page_reading_and_removing_older_messages(acceptance):
    client = acceptance.client
    first, second, _ = map(authorization, acceptance.people)
    asyncio.run(seed_results(acceptance, ["success"] * 3))
    latest, middle, oldest = (item["id"] for item in messages(client, first)["items"])
    summary_path = f"{NOTIFICATIONS}/unread"

    def visible_summary(headers):
        return data(client.get(summary_path, params={"include_active_count": True}, headers=headers))

    original = visible_summary(first)
    assert original["active_count"] == 3
    assert "active_count" not in unread(client, first)
    assert visible_summary(second)["active_count"] == 0
    data(client.post(f"{NOTIFICATIONS}/{oldest}/read", headers=first))
    observed_read = visible_summary(first)
    assert observed_read["active_count"] == 3
    assert observed_read["unread_count"] == 2
    assert observed_read["latest_id"] == latest
    preview = data(client.get(f"{NOTIFICATIONS}/read", headers=first))
    data(client.post(f"{NOTIFICATIONS}/{middle}/read", headers=first))
    before_clear = visible_summary(first)
    data(client.delete(f"{NOTIFICATIONS}/read", params={"before": preview["before"]}, headers=first))
    after_clear = visible_summary(first)
    assert after_clear["latest_id"] == before_clear["latest_id"] == latest
    assert after_clear["unread_count"] == before_clear["unread_count"] == 1
    assert before_clear["active_count"] == 3 and after_clear["active_count"] == 2


def test_current_role_hides_restricted_result_and_expiry_disables_the_target(acceptance):
    client = acceptance.client
    first, _, observer = map(authorization, acceptance.people)
    received = upload(client, observer, name="权限与过期样本")
    expiry = datetime.now(timezone.utc) - timedelta(seconds=1)
    asyncio.run(seed_results(acceptance, ["failed"], target_id=received["version_id"], expiry=expiry))
    (expired,) = messages(client, first)["items"]
    open_expired = f'{NOTIFICATIONS}/{expired["id"]}/open'
    target = data(client.post(open_expired, headers=first))["target"]
    assert target == {"status": "expired", "model_id": None, "version_id": None}

    asyncio.run(seed_results(acceptance, ["failed"], target_id=received["version_id"]))
    restricted = messages(client, first)["items"][0]
    user_types = [
        "binary_change",
        "binary_repair",
        "change_mapping",
        "change_zip",
        "classification_change",
        "identification",
        "image_map_publication",
        "pdf_report",
        "vector_export",
    ]
    assert unread(client, first)["allowed_types"] == sorted([*user_types, "model_validation"])
    execute_sql(acceptance, "UPDATE user_info SET is_admin = false WHERE phone = :phone", phone=PHONES[0])
    assert unread(client, first) == {"unread_count": 1, "latest_id": restricted["id"], "allowed_types": user_types}
    assert reminders(client, first)["counts"] == EMPTY_COUNTS
    listing = messages(client, first)["items"]
    assert all(item["outcome"] is None and item["reason"] is None for item in listing)
    assert "隔离样本" not in str(listing)
    assert "仅用于验收" not in str(listing)
    opened = data(client.post(f'{NOTIFICATIONS}/{restricted["id"]}/open', headers=first))
    assert opened["target"] == {"status": "forbidden", "model_id": None, "version_id": None}
    assert opened["item"]["outcome"] is None
    assert opened["item"]["reason"] is None
    assert client.get(
        f'/api/models/{received["model_id"]}/versions/{received["version_id"]}/diagnostics', headers=first,
    ).status_code == 403
