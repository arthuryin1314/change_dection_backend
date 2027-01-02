import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import text

from tests.support.accounts import account_closure_confirmation, confirm_account_closure
from tests.support.binary_change import BinaryContainers, TASKS, consumer, pair, register_binary, submit
from tests.support.inference import switch_owner, wait_for_blocked_request
from tests.support.postgres import POSTGRES_MARKS
from utils.security.jwt_utils import create_history_deletion_token


pytestmark = POSTGRES_MARKS


@pytest.fixture
def saved_history(inference_env):
    env = inference_env
    model = register_binary(env)
    task = submit(env, {**pair(env), "model_id": model["model_id"]})
    assert asyncio.run(consumer(env, BinaryContainers()).run_once())
    task_id = task["task_id"]
    result_url = f"{TASKS}/{task_id}/result"
    result = env.client.get(result_url).json()["data"]
    assert result["changed_pixels"] > 0
    return env, model, task_id, result_url, result


@pytest.fixture
def damaged_history(saved_history):
    env, _, task_id, _, _ = saved_history
    (env.binary_root / task_id / "binary.tif").unlink()
    return saved_history


@pytest.fixture
def same_source_history(saved_history):
    env, _, task_id, _, _ = saved_history
    copy_id = uuid4().hex
    target = env.binary_root / task_id / "binary.tif"
    copy = env.binary_root / copy_id / "binary.tif"
    copy.parent.mkdir()
    copy.write_bytes(target.read_bytes())
    with env.connection.cursor() as cursor:
        cursor.execute("""
            INSERT INTO binary_change_results (id,user_id,identity_sha256,inputs,model,artifact,succeeded_at)
            SELECT %s,user_id,identity_sha256,inputs,model,artifact,succeeded_at
            FROM binary_change_results WHERE id=%s
        """, (copy_id, task_id))
        cursor.execute("""
            INSERT INTO inference_jobs (id,binary_result_id,version_id,image_path,status,created_at,finished_at)
            SELECT %s,%s,version_id,image_path,status,created_at,finished_at
            FROM inference_jobs WHERE binary_result_id=%s
        """, (uuid4().hex, copy_id, task_id))
    return saved_history, copy_id, target


def test_repair_acceptance_repeats_one_operation_and_keeps_saved_history(damaged_history):
    env, _, _, result_url, result = damaged_history

    first_id, second_id = str(uuid4()), str(uuid4())
    for request_id in (first_id, first_id, second_id):
        response = env.client.post(f"{result_url}/repairs", json={"request_id": request_id})
        assert response.status_code == 202, response.text
        repair = response.json()["data"]
        assert repair["request_id"] == request_id
        assert repair["status"] == "QUEUED"
        checked = env.client.get(f"{result_url}/repairs/requests/{request_id}")
        assert checked.status_code == 200, checked.text
        assert checked.json()["data"] == repair
        if request_id == first_id:
            original_repair_id = repair["id"]
        assert repair["id"] == original_repair_id

    saved = env.client.get(result_url).json()["data"]
    assert saved["status"] == "SUCCEEDED"
    assert saved["changed_pixels"] == result["changed_pixels"]
    assert saved["raster_status"] == "missing"
    history = env.client.get(f"{TASKS}/history").json()["data"]
    assert history["total"] == 1


def test_repair_checks_the_pinned_version_even_when_a_newer_version_is_current(damaged_history):
    env, original_model, _, url, _ = damaged_history
    new_model = register_binary(env, version="2.0.0", model_id=original_model["model_id"])
    model_url = f'/api/models/{original_model["model_id"]}/versions'
    assert env.client.post(f'{model_url}/{new_model["version_id"]}/production').is_success
    assert env.client.post(f'{model_url}/{original_model["version_id"]}/offline').is_success

    checked = env.client.post(f"{url}/check").json()["data"]
    assert checked["raster_status"] == "missing"
    assert checked["original_version_status"] == "OFFLINE"
    assert checked["current_model"]["version"] == "2.0.0"
    assert not checked["repair_allowed"]
    repair = env.client.post(f"{url}/repairs", json={"request_id": str(uuid4())})
    assert repair.status_code == 409, repair.text
    assert repair.json()["data"]["error_code"] == "MODEL_VERSION_OFFLINE"
    assert not asyncio.run(consumer(env, BinaryContainers()).run_once())


def test_deleting_history_tombstones_the_repair_receipt_and_message(damaged_history):
    env, _, task_id, url, _ = damaged_history
    request_id = str(uuid4())
    receipt_url = f"{url}/repairs/requests/{request_id}"
    unknown = env.client.get(receipt_url)
    assert unknown.status_code == 404
    assert unknown.json()["data"]["resubmission_allowed"] is True
    accepted = env.client.post(f"{url}/repairs", json={"request_id": request_id})
    assert accepted.status_code == 202, accepted.text
    personal_id = accepted.json()["data"]["personal_task_id"]
    detail = env.client.get(f"/api/tasks/{personal_id}")
    assert detail.status_code == 200, detail.text
    assert detail.json()["data"]["target"]["history_available"] is True
    assert detail.json()["data"]["target"]["result_id"] == task_id

    delete_url = "/api/change-results/history"
    preview = env.client.post(f"{delete_url}/delete-preview", json={"result_ids": [f"binary:{task_id}"]})
    assert preview.json()["data"]["deletable_ids"] == [f"binary:{task_id}"]
    deleted = env.client.post(f"{delete_url}/delete-confirm", json={
        "confirmation_token": preview.json()["data"]["confirmation_token"],
    })
    assert deleted.json()["data"]["deleted_ids"] == [f"binary:{task_id}"]
    assert env.client.get(receipt_url).status_code == 410
    assert env.client.post(f"{url}/repairs", json={"request_id": request_id}).status_code == 410
    assert env.client.get(f"/api/tasks/{personal_id}").status_code == 404
    assert not asyncio.run(consumer(env, BinaryContainers()).run_once())

    items = env.client.get("/api/notifications").json()["data"]["items"]
    repair_messages = [item for item in items if item["operation_type"] == "binary_repair"]
    assert [item["outcome"] for item in repair_messages] == ["cancelled"]
    message_id = repair_messages[0]["id"]
    message_url = f"/api/notifications/{message_id}/open"
    assert env.client.post(message_url).json()["data"]["target"]["status"] == "deleted"
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE operation_notifications SET target_expires_at = now() WHERE id = %s", (message_id,))
    assert env.client.post(message_url).json()["data"]["target"]["status"] == "expired"
    switch_owner(env)
    foreign = env.client.get(receipt_url)
    assert foreign.status_code == 404
    assert foreign.json()["data"]["resubmission_allowed"] is False
    assert env.client.post(message_url).status_code == 404
    assert env.client.get(f"{TASKS}/history").json()["data"]["total"] == 0


@pytest.mark.parametrize("changed_scope", ["new-queued", "same-count-replacement", "newly-repaired"])
def test_deletion_reconfirms_when_repair_changes_the_previewed_scope(damaged_history, changed_scope):
    env, _, task_id, url, _ = damaged_history
    deletion_url = "/api/change-results/history"

    def preview():
        response = env.client.post(f"{deletion_url}/delete-preview", json={"result_ids": [f"binary:{task_id}"]})
        assert response.status_code == 200, response.text
        return response.json()["data"]

    def accept():
        response = env.client.post(f"{url}/repairs", json={"request_id": str(uuid4())})
        assert response.status_code == 202, response.text

    if changed_scope == "same-count-replacement":
        accept()
    original = preview()
    if changed_scope == "same-count-replacement":
        runtime = BinaryContainers()
        runtime.failure = "OUTPUT_INVALID"
        assert asyncio.run(consumer(env, runtime).run_once())
    accept()
    if changed_scope == "newly-repaired":
        assert asyncio.run(consumer(env, BinaryContainers()).run_once())

    stale = env.client.post(f"{deletion_url}/delete-confirm", json={"confirmation_token": original["confirmation_token"]})
    assert stale.status_code == 409, stale.text
    assert stale.json()["data"]["error_code"] == "HISTORY_DELETE_PREVIEW_CHANGED"
    assert env.client.get(url).status_code == 200

    updated = preview()
    assert original["binary_repairs_to_stop"] == int(changed_scope == "same-count-replacement")
    assert updated["binary_repairs_to_stop"] == int(changed_scope != "newly-repaired")
    response = env.client.post(f"{deletion_url}/delete-confirm", json={"confirmation_token": updated["confirmation_token"]})
    assert response.json()["data"]["deleted_ids"] == [f"binary:{task_id}"]


@pytest.mark.parametrize("damage", ["missing", "corrupt"])
def test_deletion_reconfirms_after_recheck_restores_a_same_source_copy(same_source_history, damage):
    (env, _, task_id, url, _), _, target = same_source_history
    original_bytes = target.read_bytes()
    if damage == "missing":
        target.unlink()
    else:
        target.write_bytes(b"corrupt raster")
    deletion_url = "/api/change-results/history"
    result_ids = {"result_ids": [f"binary:{task_id}"]}
    preview = env.client.post(f"{deletion_url}/delete-preview", json=result_ids).json()["data"]
    checked = env.client.post(f"{url}/check")
    assert checked.status_code == 200, checked.text
    assert checked.json()["data"]["raster_status"] == "available"
    assert checked.json()["data"]["repair"] is None

    stale = env.client.post(f"{deletion_url}/delete-confirm", json={"confirmation_token": preview["confirmation_token"]})
    assert stale.status_code == 409, stale.text
    assert stale.json()["data"]["error_code"] == "HISTORY_DELETE_PREVIEW_CHANGED"
    assert target.read_bytes() == original_bytes
    fresh = env.client.post(f"{deletion_url}/delete-preview", json=result_ids).json()["data"]
    assert preview["binary_rasters_to_delete"] == int(damage == "corrupt")
    assert fresh["binary_rasters_to_delete"] == 1
    assert env.client.post(f"{deletion_url}/delete-confirm", json={
        "confirmation_token": fresh["confirmation_token"],
    }).json()["data"]["deleted_ids"] == result_ids["result_ids"]


@pytest.mark.parametrize("legacy_token", [False, True], ids=["with-raster-signatures", "legacy"])
def test_deletion_rechecks_other_history_after_same_selection_changes(same_source_history, legacy_token):
    (env, _, task_id, _, _), copy_id, _ = same_source_history
    deletion_url = "/api/change-results/history"
    first_id, second_id = f"binary:{task_id}", f"binary:{copy_id}"
    if legacy_token:
        batch_token = create_history_deletion_token(env.user.id, "classification", [first_id, second_id])
    else:
        batch = env.client.post(f"{deletion_url}/delete-preview", json={"result_ids": [first_id, second_id]}).json()["data"]
        batch_token = batch["confirmation_token"]
    first = env.client.post(f"{deletion_url}/delete-preview", json={"result_ids": [first_id]}).json()["data"]
    assert env.client.post(f"{deletion_url}/delete-confirm", json={
        "confirmation_token": first["confirmation_token"],
    }).json()["data"]["deleted_ids"] == [first_id]

    confirmed = env.client.post(f"{deletion_url}/delete-confirm", json={"confirmation_token": batch_token})
    assert confirmed.status_code == 409, confirmed.text
    fresh = confirmed.json()["data"]["preview"]
    assert fresh["deletable_ids"] == [second_id]
    assert fresh["excluded"][0]["result_id"] == first_id
    response = env.client.post(f"{deletion_url}/delete-confirm", json={"confirmation_token": fresh["confirmation_token"]})
    assert response.json()["data"]["deleted_ids"] == [second_id]


@pytest.mark.parametrize("repair_wins", [True, False], ids=["repair-lock-first", "closure-lock-first"])
def test_repair_acceptance_and_account_closure_use_the_same_account_lock(damaged_history, monkeypatch, repair_wins):
    from services.accounts import account_closure
    from services.binary_change import repairs
    from services.image import storage

    env, _, _, url, _ = damaged_history
    monkeypatch.setattr(storage, "IMAGE_DIR", env.root)
    confirmation = account_closure_confirmation(env.client)
    entered, release = Event(), Event()
    account_lock_holders = []
    if repair_wins:
        lock_inputs = repairs.lock_inputs

        async def pause_after_admission_lock(db, *args):
            account_lock_holders.append(await db.scalar(text("SELECT pg_backend_pid()")))
            entered.set()
            assert await asyncio.to_thread(release.wait, 15)
            return await lock_inputs(db, *args)

        monkeypatch.setattr(repairs, "lock_inputs", pause_after_admission_lock)
    else:
        load_images = account_closure.crud_images.images_for_owner

        async def pause_after_closure_lock(db, *args, **kwargs):
            account_lock_holders.append(await db.scalar(text("SELECT pg_backend_pid()")))
            entered.set()
            assert await asyncio.to_thread(release.wait, 15)
            return await load_images(db, *args, **kwargs)

        monkeypatch.setattr(account_closure.crud_images, "images_for_owner", pause_after_closure_lock)

    def repair():
        return env.client.post(f"{url}/repairs", json={"request_id": str(uuid4())})

    def close():
        return confirm_account_closure(env.client, confirmation=confirmation)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(repair if repair_wins else close)
        try:
            assert entered.wait(10)
            second = pool.submit(close if repair_wins else repair)
            wait_for_blocked_request(env, account_lock_holders[0], second)
        finally:
            release.set()
        first_response, second_response = first.result(timeout=10), second.result(timeout=10)
    accepted, closed = (first_response, second_response) if repair_wins else (second_response, first_response)
    assert accepted.status_code == (202 if repair_wins else 404), accepted.text
    assert closed.status_code == (409 if repair_wins else 200), closed.text
    if repair_wins:
        personal_task_id = accepted.json()["data"]["personal_task_id"]
        assert closed.json()["data"]["blockers"] == [
            {"kind": "binary_repair", "count": 1, "targets": [{"type": "task", "id": str(personal_task_id)}]},
        ]
