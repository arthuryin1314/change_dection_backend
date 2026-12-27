import json

from fastapi.testclient import TestClient

from tests.benchmark.server.events import ServerEvents
from tests.benchmark.server.stages import observe_service_stages
from tests.support.inference import Containers, register, worker
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


def test_detailed_timing_preserves_identification_acceptance_and_job_reuse(inference_env):
    env = inference_env
    model = register(env)
    run_id = "0123456789abcdef0123456789abcdef"
    output = env.root / "server.jsonl"
    payload = {"image_id": env.image_id, "model_id": model["model_id"]}
    with output.open("x", encoding="utf-8") as stream:
        events = ServerEvents(run_id, stream)
        with observe_service_stages(events, worker(env, Containers())), TestClient(events.wrap(env.client.app)) as client:
            for index in range(1, 3):
                response = client.post("/api/identification-results", json=payload, headers={
                    "x-baseline-request": f"{run_id}/u001/submit/1/{index}",
                })
                assert response.status_code == 202, response.text

    rows = [json.loads(line) for line in output.read_text(encoding="utf-8").splitlines()]
    staged = [row for row in rows if row["event"] == "internal_staged"]
    assert [row["source"] for row in staged] == ["CREATED", "WAITING"]
    assert staged[0]["classificationResultId"] == staged[1]["classificationResultId"]
    assert staged[0]["jobId"] == staged[1]["jobId"]
    assert [row["jobId"] for row in rows if row["event"] == "internal_queued"] == [staged[0]["jobId"]]
