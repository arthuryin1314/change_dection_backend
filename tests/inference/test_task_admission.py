"""Concurrency contracts for the three task entrypoints."""

import asyncio
from concurrent.futures import Future, ThreadPoolExecutor, TimeoutError
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import event, text
from sqlalchemy.ext.asyncio import AsyncSession

from services.change import submissions
from services.image import storage
from tests.support import binary_change
from tests.support.accounts import account_closure_confirmation, confirm_account_closure
from tests.support.inference import Containers, register, wait_for_blocked_request, worker
from tests.support.postgres import POSTGRES_MARKS
from utils.security.get_user_by_token import get_current_user
from utils.security.jwt_utils import create_access_token


pytestmark = POSTGRES_MARKS


IDENTIFICATION = "/api/identification-results"
COMPARISON = "/api/change-results"


@pytest.mark.parametrize("same_pixels", [False, True], ids=["distinct-pixels", "shared-pixels"])
def test_new_comparison_checks_submission_and_periods_within_query_budget(inference_env, monkeypatch, same_pixels):
    env = inference_env
    model = register(env)
    payload = {**binary_change.pair(env), "model_id": model["model_id"], "request_id": str(uuid4())}
    if same_pixels:
        (env.root / "after.tif").write_bytes(env.source.read_bytes())
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: None)
    engine = env.sessions.kw["bind"].sync_engine
    submission_queries = []
    classification_queries = []

    def count_queries(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT") and "change_requests" in statement:
            submission_queries.append(statement)
        if statement.startswith("SELECT") and "classification_results" in statement:
            classification_queries.append(statement)

    event.listen(engine, "before_cursor_execute", count_queries)
    try:
        response = env.client.post(COMPARISON, json=payload)
    finally:
        event.remove(engine, "before_cursor_execute", count_queries)

    assert response.status_code == 202, response.text
    receipt = env.client.get(f'{COMPARISON}/{payload["request_id"]}')
    assert receipt.status_code == 202, receipt.text
    assert receipt.json()["data"]["task_id"] == response.json()["data"]["task_id"]
    assert len(submission_queries) <= 3
    # Shared pixels also look up the job staged for the first image.
    assert len(classification_queries) <= (6 if same_pixels else 5)
    periods = response.json()["data"]["periods"]
    assert periods["before"]["source"] == "CREATED"
    assert periods["after"]["source"] == ("WAITING" if same_pixels else "CREATED")


@pytest.mark.parametrize(("endpoint", "receipt_table", "task_field"), [
    (IDENTIFICATION, "identification_requests", "task_id"),
    (binary_change.TASKS, "binary_change_requests", "personal_task_id"),
])
def test_new_attempt_records_primary_receipt_within_query_budget(inference_env, endpoint, receipt_table, task_field):
    env = inference_env
    if endpoint == IDENTIFICATION:
        model = register(env)
        selected = {"image_id": env.image_id}
    else:
        model = binary_change.register_binary(env)
        selected = binary_change.pair(env)
    request_id = str(uuid4())
    payload = {**selected, "model_id": model["model_id"], "request_id": request_id}
    engine = env.sessions.kw["bind"].sync_engine
    receipt_queries = []

    def count_receipts(conn, cursor, statement, parameters, context, executemany):
        if statement.startswith("SELECT") and receipt_table in statement:
            receipt_queries.append(statement)

    event.listen(engine, "before_cursor_execute", count_receipts)
    try:
        response = env.client.post(endpoint, json=payload)
    finally:
        event.remove(engine, "before_cursor_execute", count_receipts)

    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert data["request_id"] == request_id
    assert data[task_field] is not None
    recovered = env.client.get(f"{endpoint}/requests/{request_id}")
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["data"][task_field] == data[task_field]
    assert len(receipt_queries) <= 3


def pause_first_commit(monkeypatch) -> tuple[Future[int], Event]:
    commit = AsyncSession.commit
    entered: Future[int] = Future()
    release = Event()

    async def pause(db):
        if not entered.done():
            pid = await db.scalar(text("SELECT pg_backend_pid()"))
            assert pid is not None
            entered.set_result(pid)
            assert await asyncio.to_thread(release.wait, 10), "测试未释放先行事务"
        return await commit(db)

    monkeypatch.setattr(AsyncSession, "commit", pause)
    return entered, release


@pytest.mark.parametrize("endpoint", [IDENTIFICATION, COMPARISON, binary_change.TASKS], ids=[
    "identification", "comparison", "binary-change",
])
def test_other_account_can_submit_to_same_model_while_first_submission_commits(inference_env, monkeypatch, endpoint):
    env = inference_env
    model = binary_change.register_binary(env) if endpoint == binary_change.TASKS else register(env)
    images = {"image_id": env.image_id} if endpoint == IDENTIFICATION else binary_change.pair(env)
    monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: None)
    with env.connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO user_info (username,phone,password) "
            "VALUES ('second-submitter','13900000061','fixture') RETURNING id"
        )
        other_user_id = cursor.fetchone()[0]
        other_images = {}
        for key, image_id in images.items():
            cursor.execute(
                "INSERT INTO images (user_id,image_name,img_path,capture_date) "
                "SELECT %s,image_name,img_path,capture_date FROM images WHERE id=%s RETURNING id",
                (other_user_id, image_id),
            )
            other_images[key] = cursor.fetchone()[0]
    env.client.app.dependency_overrides.pop(get_current_user)

    entered, release = pause_first_commit(monkeypatch)

    def submit(user_id, selected_images):
        return env.client.post(
            endpoint,
            headers={"Authorization": f"Bearer {create_access_token(user_id)}"},
            json={**selected_images, "model_id": model["model_id"], "request_id": str(uuid4())},
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(submit, env.user.id, images)
        try:
            entered.result(timeout=5)
            second = pool.submit(submit, other_user_id, other_images)
            try:
                second_response = second.result(timeout=3)
            except TimeoutError:
                pytest.fail("不同账号使用同一个模型提交时，等待了先行请求落库")
            assert second_response.status_code == 202, second_response.text
        finally:
            release.set()
        first_response = first.result(timeout=5)
    assert first_response.status_code == 202, first_response.text


@pytest.mark.parametrize("submission_first", [True, False], ids=["submission-first", "offline-first"])
def test_model_offline_and_admission_serialize(inference_env, monkeypatch, submission_first):
    env = inference_env
    model = register(env)
    payload = {"image_id": env.image_id, "model_id": model["model_id"], "request_id": str(uuid4())}
    offline_path = f'/api/models/{model["model_id"]}/versions/{model["version_id"]}/offline'
    entered, release = pause_first_commit(monkeypatch)

    def submit():
        return env.client.post(IDENTIFICATION, json=payload)

    def offline():
        return env.client.post(offline_path)

    first, second = (submit, offline) if submission_first else (offline, submit)
    with ThreadPoolExecutor(max_workers=2) as pool:
        winner = pool.submit(first)
        try:
            blocker_pid = entered.result(timeout=5)
            loser = pool.submit(second)
            wait_for_blocked_request(env, blocker_pid, loser)
        finally:
            release.set()
        first_response, second_response = winner.result(timeout=5), loser.result(timeout=5)

    offline_response = second_response if submission_first else first_response
    assert offline_response.status_code == 200, offline_response.text
    submit_response = first_response if submission_first else second_response
    if submission_first:
        assert submit_response.status_code == 202, submit_response.text
        receipt = env.client.get(f'{IDENTIFICATION}/requests/{payload["request_id"]}')
        assert receipt.status_code == 200, receipt.text
        assert receipt.json()["data"]["source"]["model"]["version_id"] == model["version_id"]
    else:
        assert submit_response.status_code == 409, submit_response.text
        assert submit_response.json()["data"]["error_code"] == "MODEL_NO_CURRENT_VERSION"


@pytest.mark.parametrize("endpoint", [IDENTIFICATION, COMPARISON, binary_change.TASKS], ids=[
    "identification", "comparison", "binary-change",
])
@pytest.mark.parametrize("submission_first", [True, False], ids=["submission-first", "closure-first"])
def test_task_submission_and_account_closure_serialize(inference_env, monkeypatch, endpoint, submission_first):
    env = inference_env
    if endpoint == binary_change.TASKS:
        model = binary_change.register_binary(env)
        request = {**binary_change.pair(env), "model_id": model["model_id"]}
    else:
        model = register(env)
        request = {"image_id": env.image_id, "model_id": model["model_id"]}
        if endpoint == COMPARISON:
            images = binary_change.pair(env)
            # Complete both classifications so closure must check the comparison itself.
            runner = worker(env, Containers())
            for image_id in images.values():
                response = env.client.post(IDENTIFICATION, json={**request, "image_id": image_id})
                assert response.status_code == 202, response.text
                assert asyncio.run(runner.run_once())
            request = {**images, "model_id": model["model_id"], "request_id": str(uuid4())}
            monkeypatch.setattr(submissions, "schedule_change_orchestration", lambda *args: None)

    monkeypatch.setattr(storage, "IMAGE_DIR", env.root)
    confirmation = account_closure_confirmation(env.client)
    entered, release = pause_first_commit(monkeypatch)

    def submit_task():
        return env.client.post(endpoint, json=request)

    def close_account():
        return confirm_account_closure(env.client, confirmation=confirmation)

    first, second = (submit_task, close_account) if submission_first else (close_account, submit_task)
    with ThreadPoolExecutor(max_workers=2) as pool:
        winner = pool.submit(first)
        try:
            blocker_pid = entered.result(timeout=5)
            loser = pool.submit(second)
            wait_for_blocked_request(env, blocker_pid, loser)
        finally:
            release.set()
        first_response, second_response = winner.result(timeout=10), loser.result(timeout=10)

    if submission_first:
        assert first_response.status_code == 202, first_response.text
        assert second_response.status_code == 409, second_response.text
        if endpoint == COMPARISON:
            assert "地物分类对比任务" in second_response.json()["message"]
    else:
        assert first_response.status_code == 200, first_response.text
        assert second_response.status_code == 404, second_response.text
        assert second_response.json()["message"] == {
            IDENTIFICATION: "未找到当前账号，无法提交识别任务，请重新登录",
            COMPARISON: "未找到当前账号，无法提交检测任务，请重新登录",
            binary_change.TASKS: "未找到当前账号，请重新登录",
        }[endpoint]
        assert not asyncio.run(worker(env, Containers()).run_once())
