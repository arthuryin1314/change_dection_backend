import asyncio
import json
from uuid import uuid4

import pytest
import rasterio
from rasterio.transform import from_origin

from tests.support.binary_change import BinaryContainers, consumer, pair, register_binary, submit
from tests.support.inference import switch_owner
from tests.support.postgres import POSTGRES_MARKS
from tests.support.vector_exports import process_export, vector_request


pytestmark = POSTGRES_MARKS


def test_binary_history_and_message_keep_saved_result_after_later_job_failure(inference_env):
    env = inference_env
    request = {**pair(env), "model_id": register_binary(env)["model_id"], "request_id": str(uuid4())}
    task = submit(env, request)
    binary_id = task["task_id"]
    assert asyncio.run(consumer(env, BinaryContainers()).run_once())
    (message,) = env.client.get("/api/notifications").json()["data"]["items"]
    history_url = "/api/change-results/history/unified"
    history_base = history_url.removesuffix("/unified")
    result_url = f"/api/binary-change-tasks/{binary_id}/result"
    deletion = {"result_ids": [f"binary:{binary_id}"]}
    initial = env.client.get(history_url, params={"mode": "binary"}).json()["data"]["items"][0]
    raster = env.client.get(f"{result_url}/raster").content
    saved = env.client.get(result_url).json()["data"]

    # Construct an internal follow-up execution of a successful history item.
    with env.connection.cursor() as cursor:
        cursor.execute(
            "UPDATE inference_jobs SET status='QUEUED', started_at=NULL, finished_at=NULL WHERE binary_result_id=%s",
            (binary_id,),
        )
    waiting = env.client.get(history_url, params={"mode": "binary"}).json()["data"]
    assert waiting["items"] == [initial]
    pending_deletion = env.client.post(f"{history_base}/delete-preview", json=deletion)
    assert pending_deletion.status_code == 200, pending_deletion.text
    assert pending_deletion.json()["data"]["deletable_ids"] == []
    runtime = BinaryContainers()
    runtime.failure = "TIMEOUT"
    assert asyncio.run(consumer(env, runtime).run_once())

    failed = env.client.get(history_url, params={"mode": "binary"}).json()["data"]
    assert failed["items"] == [initial]
    assert env.client.get(f"{result_url}/raster").content == raster
    assert env.client.get(result_url).json()["data"]["changed_pixels"] == saved["changed_pixels"]
    (env.binary_root / binary_id / "binary.tif").write_bytes(b"damaged result")
    opened = env.client.post(f"/api/notifications/{message['id']}/open").json()["data"]
    assert opened["item"]["outcome"] == "success"
    personal = env.client.get(f"/api/tasks/{opened['target']['task_id']}").json()["data"]
    assert personal["target"]["id"] == binary_id
    assert personal["target"]["result_id"] == binary_id
    assert personal["target"]["history_succeeded"] is True
    damaged = env.client.get(result_url).json()["data"]
    assert damaged["raster_status"] == "corrupt"
    assert damaged["changed_pixels"] == saved["changed_pixels"]

    preview = env.client.post(f"{history_base}/delete-preview", json=deletion)
    assert preview.status_code == 200, preview.text
    confirm = env.client.post(f"{history_base}/delete-confirm", json={
        "confirmation_token": preview.json()["data"]["confirmation_token"],
    })
    assert confirm.status_code == 200, confirm.text
    assert confirm.json()["data"]["deleted_ids"] == [f"binary:{binary_id}"]
    assert env.client.get(result_url).status_code == 404
    assert env.client.post(f"/api/notifications/{message['id']}/open").json()["data"]["target"]["status"] == "deleted"
    assert env.client.get(f"/api/binary-change-tasks/requests/{request['request_id']}").status_code == 410
    assert env.client.post("/api/binary-change-tasks", json=request).status_code == 410


def test_unified_history_paginates_across_modes_and_keeps_legacy_detail(inference_env):
    env = inference_env
    with rasterio.open(env.source, "r+") as source:
        source.crs = "EPSG:6933"
        source.transform = from_origin(100000, 3100000, 100, 100)
    request = {**pair(env), "model_id": register_binary(env)["model_id"]}
    binary = submit(env, request)["task_id"]
    assert asyncio.run(consumer(env, BinaryContainers()).run_once())
    legacy_matrix = [[3, 2, 0, 0, 0, 0], [2, 3, 0, 0, 0, 0]] + [[0] * 6 for _ in range(4)]
    with env.connection.cursor() as cursor:
        cursor.execute(
            """INSERT INTO change_results
                (request_id, user_id, calculation_version, grid_policy_version,
                 status, phase, submitted_inputs, lease_owner, started_at, heartbeat_at,
                 completed_at, calculated_at, created_at, before_snapshot, matrix_m2)
                VALUES ('legacy', %s, 'test', 'test', 'SUCCEEDED', 'SUCCEEDED', '{}',
                        'legacy', '2025-01-03', '2025-01-03', '2025-01-03', '2025-01-03', '2025-01-03',
                        '{"source":{"image":{"name":"旧前期"},"model":{"name":"旧模型"}}}', %s) RETURNING id""",
            (env.user.id, json.dumps(legacy_matrix)),
        )
        legacy = cursor.fetchone()[0]
    base = "/api/change-results/history"
    first = env.client.get(f"{base}/unified", params={"page_size": 1})
    assert first.status_code == 200, first.text
    data = first.json()["data"]
    assert (data["total"], data["page"], data["page_size"]) == (2, 1, 1)
    assert [(item["mode"], item["result_id"]) for item in data["items"]] == [("binary", binary)]
    binary_source = data["items"][0]["source"]
    assert binary_source["model"]["name"] == "二值检测"
    assert binary_source["after"]["capture_date"] == "2025-01-01"
    second = env.client.get(f"{base}/unified", params={"page_size": 1, "page": 2}).json()["data"]
    classification = second["items"][0]
    assert (classification["mode"], classification["result_id"]) == ("classification", legacy)
    assert classification["result_status"] == "AVAILABLE"
    assert classification["model_available"] is False
    assert classification["source"]["before"] == {"name": "旧前期", "capture_date": None}
    assert classification["source"]["model"]["name"] == "旧模型"
    for mode, result_id in (("binary", binary), ("classification", legacy)):
        filtered = env.client.get(f"{base}/unified", params={"mode": mode}).json()["data"]
        assert (filtered["total"], filtered["items"][0]["result_id"]) == (1, result_id)
    assert env.client.get(f"{base}/{legacy}").json()["data"]["matrix_m2"] == legacy_matrix
    binary_url = f"/api/binary-change-tasks/{binary}"
    task = env.client.get(binary_url).json()["data"]
    raster = env.binary_root / binary / "binary.tif"
    raster_bytes = raster.read_bytes()
    raster.unlink()
    for params in ({}, {"mode": "binary"}):
        items = env.client.get(f"{base}/unified", params=params).json()["data"]["items"]
        assert [(item["result_id"], item["result_status"]) for item in items if item["mode"] == "binary"] == [
            (binary, "AVAILABLE"),
        ]
    detail = env.client.get(f"{binary_url}/result")
    assert detail.status_code == 200, detail.text
    missing = detail.json()["data"]
    assert {key: missing[key] for key in ("task_id", "status", "source", "history_succeeded")} == {
        key: task[key] for key in ("task_id", "status", "source", "history_succeeded")
    }
    assert missing["raster_status"] == "missing"
    assert missing["changed_pixels"] == 61
    assert missing["valid_area_m2"] == pytest.approx(610_000, abs=0.1)
    assert missing["changed_area_m2"] == pytest.approx(610_000, abs=0.1)
    assert missing["change_ratio"] == 1.0
    for suffix in ("preview", "raster", "report.pdf"):
        response = env.client.get(f"{binary_url}/result/{suffix}")
        assert response.status_code == 409, response.text
        assert response.json()["data"]["raster_status"] == "missing"
    assert env.client.get(f"{binary_url}/result/vector?format=gpkg").status_code == 410
    vector = process_export(env, vector_request("binary_change", binary))
    assert vector["status"] == "failed"
    assert vector["reason"] == "缺少原始结果栅格，无法导出矢量。"

    raster.write_bytes(raster_bytes)
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE binary_change_results SET artifact='null'::json WHERE id=%s", (binary,))
    for params in ({}, {"mode": "binary"}):
        items = env.client.get(f"{base}/unified", params=params).json()["data"]["items"]
        assert [(item["result_id"], item["result_status"]) for item in items if item["mode"] == "binary"] == [
            (binary, "INCOMPLETE"),
        ]
    assert env.client.get(binary_url).json()["data"] == task
    detail = env.client.get(f"{binary_url}/result")
    assert detail.status_code == 200, detail.text
    unverified = detail.json()["data"]
    assert {key: unverified[key] for key in ("task_id", "status", "source", "history_succeeded")} == {
        key: task[key] for key in ("task_id", "status", "source", "history_succeeded")
    }
    assert unverified["raster_status"] == "pending_verification"
    for field in ("artifact", "changed_pixels", "valid_area_m2", "changed_area_m2", "change_ratio"):
        assert unverified[field] is None
    download = env.client.get(f"{binary_url}/result/raster")
    assert download.status_code == 409, download.text
    assert download.json()["data"]["raster_status"] == "pending_verification"
    switch_owner(env)
    assert env.client.get(f"{base}/unified").json()["data"]["total"] == 0
    assert env.client.get(f"{base}/{legacy}").status_code == 404
