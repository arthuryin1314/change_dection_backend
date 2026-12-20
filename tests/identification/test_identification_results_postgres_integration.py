"""Legacy rows remain readable and eligible for the existing startup recovery."""

import asyncio
import hashlib
import json
from datetime import datetime, timedelta, timezone
from uuid import uuid4

import numpy as np
import rasterio

from services.identification.lifecycle import recover_expired_processing_results
from services.identification.identity import ResultIdentity
from tests.support.postgres import POSTGRES_MARKS
from tests.support.inference import register, submit
from utils.classification_contract import inference_parameters
from utils.gis.classification_storage import RasterGrid, write_classification_result


pytestmark = POSTGRES_MARKS
RESULTS = "/api/identification-results"


def _seed_legacy_result(env, *, status):
    weight = env.root / "legacy.pth"
    weight.write_bytes(b"historical weight")
    result_id = uuid4().hex
    with rasterio.open(env.source, "r+") as source:
        source.crs = "EPSG:4326"
        source.transform = rasterio.transform.from_origin(121, 32, 0.00001, 0.00001)
    identity = ResultIdentity(
        user_id=env.user.id,
        image_content_sha256=hashlib.sha256(env.source.read_bytes()).hexdigest(),
        weight_content_sha256=hashlib.sha256(weight.read_bytes()).hexdigest(),
        inference_parameters=inference_parameters(),
    )
    with rasterio.open(env.source) as source:
        grid = RasterGrid(source.width, source.height, source.crs, source.transform)
        valid = (source.read_masks(1) > 0).astype(np.uint8)
        bounds = source.bounds
    files = write_classification_result(env.root / "results", result_id, grid, valid, valid)
    with env.connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO model_library
                (user_id, model_name, model_type, framework, weight_file_path, model_file_path)
            VALUES (%s, '旧识别模型', 'semantic_segmentation', 'PyTorch', %s, %s)
            RETURNING id
            """,
            (env.user.id, str(weight), str(weight.with_suffix(".py"))),
        )
        model_id = cursor.fetchone()[0]
        cursor.execute(
            """
            INSERT INTO classification_results (
                id, user_id, source_image_id, source_model_id, status, identity_sha256,
                image_content_sha256, weight_content_sha256, inference_parameters,
                classification_scheme_version, pipeline_version, grid_policy_version,
                started_at, heartbeat_at, lease_expires_at, lease_owner, created_at,
                completed_at, classes_path, valid_mask_path, crs, transform, raster_width,
                raster_height, resolution, bounds
            ) VALUES (
                %s, %s, %s, %s, %s, %s, %s, %s, %s::json, %s, %s, %s,
                NOW() - INTERVAL '1 day', NOW() - INTERVAL '1 day', NOW() - INTERVAL '1 day',
                'legacy-test', NOW(), CASE WHEN %s = 'SUCCEEDED' THEN NOW() END,
                %s, %s, %s, %s::json, %s, %s, %s::json, %s::json
            )
            """,
            (result_id, env.user.id, env.image_id, model_id, status, identity.sha256(),
             identity.image_content_sha256, identity.weight_content_sha256,
             json.dumps(dict(identity.inference_parameters)), identity.classification_scheme_version,
             identity.pipeline_version, identity.grid_policy_version, status,
             str(files.classes_path), str(files.valid_mask_path), str(grid.crs),
             json.dumps(list(grid.transform)[:6]), grid.width, grid.height,
             json.dumps([grid.transform.a, -grid.transform.e]), json.dumps(list(bounds))),
        )
    return result_id, model_id, weight


def test_postgres_resolve_scopes_legacy_identity_and_never_creates_results(inference_env):  # noqa: F811
    env = inference_env
    result_id, model_id, weight = _seed_legacy_result(env, status="SUCCEEDED")
    params = {"image_id": env.image_id, "model_id": model_id}
    resolved = env.client.get(RESULTS + "/resolve", params=params)
    assert resolved.status_code == 200, resolved.text
    assert resolved.json()["data"]["status"] == "SUCCEEDED"
    result = resolved.json()["data"]["result"]
    assert result["result_id"] == result_id

    detail = env.client.get(f"{RESULTS}/{result_id}")
    assert detail.status_code == 200, detail.text
    assert "task_status" not in detail.json()["data"]
    history = env.client.get(f"{RESULTS}/history/{result_id}")
    assert history.status_code == 200, history.text
    assert history.json()["data"]["render_status"] == "AVAILABLE"
    areas = env.client.post(f"{RESULTS}/{result_id}/areas", params={"identity_sha256": result["identity_sha256"]})
    assert areas.status_code == 200, areas.text
    assert areas.json()["data"]["class_area_m2"][1] > 0
    assert env.client.get(f"{RESULTS}/{result_id}/vector", params={"format": "gpkg"}).status_code == 200

    weight.write_bytes(b"changed historical model contents")
    missing = env.client.get(RESULTS + "/resolve", params=params)
    assert missing.status_code == 200, missing.text
    assert missing.json()["data"] == {"status": "MISSING"}
    assert env.client.get(f"{RESULTS}/history").json()["data"]["total"] == 1
    with env.connection.cursor() as cursor:
        cursor.execute(
            "SELECT (SELECT count(*) FROM classification_results), (SELECT count(*) FROM inference_jobs)"
        )
        assert cursor.fetchone() == (1, 0)

    env.user.id += 1_000_000
    assert env.client.get(RESULTS + "/resolve", params=params).status_code == 404
    assert env.client.get(f"{RESULTS}/{result_id}").status_code == 404
    assert env.client.get(f"{RESULTS}/history/{result_id}").status_code == 404
    assert env.client.get(f"{RESULTS}/{result_id}/vector", params={"format": "gpkg"}).status_code == 404


def test_postgres_startup_recovery_only_expires_legacy_processing_without_a_job(inference_env):  # noqa: F811
    env = inference_env
    legacy_id, _, _ = _seed_legacy_result(env, status="PROCESSING")
    queued_id = submit(env, register(env))
    before_expiry = datetime.now(timezone.utc)
    expires_at = before_expiry + timedelta(minutes=1)
    with env.connection.cursor() as cursor:
        cursor.execute(
            "UPDATE classification_results SET lease_expires_at = %s WHERE id = %s",
            (expires_at, legacy_id),
        )

    assert asyncio.run(recover_expired_processing_results(env.sessions, now=before_expiry)) == 0
    assert env.client.get(f"{RESULTS}/{legacy_id}").json()["data"]["status"] == "PROCESSING"
    assert asyncio.run(recover_expired_processing_results(env.sessions, now=expires_at)) == 1

    expired = env.client.get(f"{RESULTS}/{legacy_id}").json()["data"]
    assert expired["status"] == "FAILED"
    assert expired["failure_detail"] == "处理进程中断，可重新提交"
    queued = env.client.get(f"{RESULTS}/{queued_id}").json()["data"]
    assert (queued["status"], queued["task_status"]) == ("PROCESSING", "QUEUED")
