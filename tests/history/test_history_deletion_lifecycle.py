import asyncio
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from threading import Event
from uuid import uuid4

import pytest
from fastapi.responses import FileResponse

from models.change_results import ChangeResult
from services.change.mapping_execution import MAPPING_OPERATION
from services.notifications.operations import register_operation
from services.personal_tasks.attempts import accept_task, record_comparison_outcome
from services.resource.recovery import recover_cleanup_operations
from tests.change.test_change_artifact_download import download_case


pytestmark = pytest.mark.postgres


@pytest.mark.parametrize("regeneration", [False, True], ids=["initial-map", "regeneration"])
def test_delete_during_mapping_settles_only_the_inflight_operation(inference_env, regeneration):
    env = inference_env
    now = datetime.now(timezone.utc)

    async def accept_comparison():
        async with env.sessions.begin() as db:
            row = ChangeResult(
                user_id=env.user.id, request_id=str(uuid4()), calculation_version="1", grid_policy_version="1",
                status="PROCESSING", phase="GENERATING_ARTIFACTS", lease_owner="history-101", started_at=now,
                heartbeat_at=now, mapping_status="RUNNING", matrix_m2={"1": {"2": 9}}, calculated_at=now,
            )
            db.add(row)
            await db.flush()
            await accept_task(db, user_id=env.user.id, kind="classification_change", business_id=str(row.id), now=now)
            if regeneration:
                await record_comparison_outcome(db, row.id, now)
                row.mapping_operation_id = await register_operation(db, operation_type=MAPPING_OPERATION,
                                                                    initiator_id=env.user.id)
            row.mapping_attempt_id = row.mapping_operation_id or uuid4()
            return row.id

    result_id = env.client.portal.call(accept_comparison)
    history = "/api/change-results/history"
    preview = env.client.post(f"{history}/delete-preview", json={"result_ids": [result_id]})
    assert preview.status_code == 200, preview.text
    token = preview.json()["data"]["confirmation_token"]
    response = env.client.post(f"{history}/delete-confirm", json={"confirmation_token": token})
    assert response.status_code == 200, response.text
    assert response.json()["data"]["deleted_ids"] == [result_id]

    messages = env.client.get("/api/notifications").json()["data"]["items"]
    assert [message["outcome"] for message in messages] == (["partial", "success"] if regeneration else ["partial"])
    assert "历史已删除" in messages[0]["reason"]
    for message in messages:
        opened = env.client.post(f"/api/notifications/{message['id']}/open")
        assert opened.json()["data"]["target"]["status"] == "deleted"


def test_delete_waits_for_open_result_artifact_stream(download_case, monkeypatch):
    env, result_id, directory = download_case
    history = "/api/change-results/history"
    url = f"{history}/{result_id}/artifacts/legend.json"
    product = directory / "legend.json"
    contents = product.read_bytes()
    began, resume = Event(), Event()
    original = FileResponse.__call__

    async def pause_stream(self, scope, receive, send):
        async def observe(message):
            if message["type"] == "http.response.start":
                began.set()
                assert await asyncio.to_thread(resume.wait, 10)
            await send(message)

        await original(self, scope, receive, observe)

    monkeypatch.setattr(FileResponse, "__call__", pause_stream)
    with ThreadPoolExecutor(1) as threads:
        request = threads.submit(env.client.get, url)
        try:
            assert began.wait(10)
            preview = env.client.post(f"{history}/delete-preview", json={"result_ids": [result_id]})
            response = env.client.post(f"{history}/delete-confirm", json={
                "confirmation_token": preview.json()["data"]["confirmation_token"],
            })
            assert response.status_code == 200, response.text
            assert env.client.get(url).status_code == 404
            assert product.read_bytes() == contents
        finally:
            resume.set()
        assert request.result(timeout=10).content == contents
    env.client.portal.call(recover_cleanup_operations, env.sessions)
    assert not product.exists()
