"""The three task entrypoints serialize admission with account closure."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from services.change import submissions
from services.image import storage
from tests.support import binary_change
from tests.support.inference import Containers, register, wait_for_blocked_request, worker
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


IDENTIFICATION = "/api/identification-results"
COMPARISON = "/api/change-results"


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
    commit = AsyncSession.commit
    ready, release = Event(), Event()
    blocker_pid = None

    async def pause_first_commit(db):
        nonlocal blocker_pid
        if not ready.is_set():
            blocker_pid = await db.scalar(text("SELECT pg_backend_pid()"))
            ready.set()
            assert await asyncio.to_thread(release.wait, 10), "测试未释放先行事务"
        return await commit(db)

    monkeypatch.setattr(AsyncSession, "commit", pause_first_commit)

    def submit_task():
        return env.client.post(endpoint, json=request)

    def close_account():
        return env.client.delete("/api/users/deleteUser")

    first, second = (submit_task, close_account) if submission_first else (close_account, submit_task)
    with ThreadPoolExecutor(max_workers=2) as pool:
        winner = pool.submit(first)
        try:
            assert ready.wait(5), "先行请求未开始提交事务"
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
