import asyncio
import json

from tests.support.binary_change import BinaryContainers, consumer, pair, register_binary, submit
from tests.support.inference import switch_owner
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


def test_unified_history_paginates_across_modes_and_keeps_legacy_detail(inference_env):
    env = inference_env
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
    (env.binary_root / binary / "binary.tif").unlink()
    for params in ({}, {"mode": "binary"}):
        items = env.client.get(f"{base}/unified", params=params).json()["data"]["items"]
        assert [(item["result_id"], item["result_status"]) for item in items if item["mode"] == "binary"] == [
            (binary, "AVAILABLE"),
        ]
    assert env.client.get(f"{binary_url}/result").status_code == 409
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE binary_change_results SET artifact='null'::json WHERE id=%s", (binary,))
    for params in ({}, {"mode": "binary"}):
        items = env.client.get(f"{base}/unified", params=params).json()["data"]["items"]
        assert [(item["result_id"], item["result_status"]) for item in items if item["mode"] == "binary"] == [
            (binary, "INCOMPLETE"),
        ]
    assert env.client.get(binary_url).json()["data"]["status"] == "SUCCEEDED"
    assert env.client.get(f"{binary_url}/result").status_code == 409
    switch_owner(env)
    assert env.client.get(f"{base}/unified").json()["data"]["total"] == 0
    assert env.client.get(f"{base}/{legacy}").status_code == 404
