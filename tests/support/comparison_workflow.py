"""Shared classification comparison setup and execution through the production queue."""

import asyncio
import time
from uuid import uuid4

import pytest
import rasterio
from rasterio.transform import from_origin

from inference_worker.worker import InferenceWorker
from services.change import orchestration as change_orchestration
from tests.support.binary_change import pair
from tests.support.inference import Containers, register


COMPARISON_RESULTS_URL = "/api/change-results"


class ComparisonContainers(Containers):
    def validate(self, manifest, image_digest, workspace, name, *, source_path, cleanup_on_exit,
                 on_inference_started=None):
        report, message = super().validate(manifest, image_digest, workspace, name,
                                           source_path=source_path, cleanup_on_exit=cleanup_on_exit,
                                           on_inference_started=on_inference_started)
        with rasterio.open(source_path) as source, rasterio.open(workspace / "output" / "mask.tif", "r+") as output:
            pixels = output.read(1)
            source_pixels = source.read(1)
            pixels[0, :2] = (0, 1) if source_pixels[0, 0] == 5 else (1, 0)
            output.write(pixels, 1)
        return report, message


@pytest.fixture
def comparison_env(inference_env, monkeypatch):
    env = inference_env
    monkeypatch.setattr(change_orchestration, "AsyncSessionLocal", env.sessions)
    monkeypatch.setenv("CHANGE_INPUT_SNAPSHOT_DIR", str(env.root / "snapshots"))
    with rasterio.open(env.source, "r+") as source:
        source.crs = "EPSG:4326"
        source.transform = from_origin(121, 32, 0.00001, 0.00001)
    try:
        yield env
    finally:
        env.client.portal.call(change_orchestration.stop_change_orchestration)


def wait_for_comparison_response(env, request_id, *, status_code=200):
    deadline = time.monotonic() + 8
    while True:
        response = env.client.get(f"{COMPARISON_RESULTS_URL}/{request_id}")
        if response.status_code == status_code:
            return response.json()["data"]
        assert response.status_code == 202, response.text
        assert time.monotonic() < deadline, response.text
        time.sleep(0.05)


def submit_and_complete_comparison(env):
    payload = {"model_id": register(env)["model_id"], **pair(env), "request_id": str(uuid4())}
    response = env.client.post(COMPARISON_RESULTS_URL, json=payload)
    assert response.status_code == 202, response.text
    runner = InferenceWorker(env.sessions, env.store, ComparisonContainers(), env.root / "jobs", env.root / "results")
    assert asyncio.run(runner.run_once())
    assert asyncio.run(runner.run_once())
    return payload, wait_for_comparison_response(env, payload["request_id"])["result_id"]
