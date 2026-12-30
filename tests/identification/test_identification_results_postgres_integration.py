"""Identification results and history against isolated PostgreSQL."""

import asyncio
from concurrent.futures import ThreadPoolExecutor
import hashlib
import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path
from threading import Event
from uuid import uuid4

import numpy as np
import rasterio
from sqlalchemy import event

from services.identification.lifecycle import recover_expired_processing_results
from services.identification.identity import ResultIdentity
from services.image import storage
from tests.support.postgres import POSTGRES_MARKS
from tests.support.inference import Containers, pause_input_preparation, register, submit, switch_owner, worker
from schemas.model.classification import inference_parameters
from utils.gis.classification_storage import RasterGrid, write_classification_result
from tests.support.vector_exports import VECTOR_URL, download_product, vector_request


pytestmark = POSTGRES_MARKS
RESULTS = "/api/identification-results"


def test_same_pixels_share_one_job_and_keep_both_selected_images(inference_env):
    env = inference_env
    model = register(env)
    alias = env.root / "alias.tif"
    alias.write_bytes(env.source.read_bytes())
    with env.connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO images (user_id, image_name, img_path, capture_date, resolution_x, resolution_y) "
            "VALUES (%s, '同内容登记', %s, '2025-01-02', 0.8, 1.2) RETURNING id",
            (env.user.id, str(alias)),
        )
        alias_id = cursor.fetchone()[0]
    first = submit(env, model)
    payload = {"image_id": alias_id, "model_id": model["model_id"]}
    second = env.client.post(RESULTS, json=payload)
    assert second.status_code == 202, second.text
    second_id = second.json()["data"]["result_id"]
    assert second_id != first
    assert env.client.post(RESULTS, json=payload).json()["data"]["result_id"] == second_id

    containers = Containers()
    executor = worker(env, containers)
    assert asyncio.run(executor.run_once())
    assert not asyncio.run(executor.run_once())
    assert len(containers.used_devices) == 1
    history = env.client.get(f"{RESULTS}/history").json()["data"]["items"]
    by_id = {record["result_id"]: record for record in history}
    assert by_id[first]["source"]["image"]["id"] == env.image_id
    assert by_id[second_id]["source"]["image"] == {
        "id": alias_id, "name": "同内容登记", "capture_date": "2025-01-02", "satellite": None, "resolution": None,
        "resolution_x": "0.8000", "resolution_y": "1.2000",
    }
    assert env.client.post(RESULTS, json=payload).json()["data"]["result_id"] == second_id


def test_single_period_result_reuse_includes_external_valid_mask(inference_env):
    env = inference_env
    with rasterio.open(env.source, "r+") as source:
        source.crs = "EPSG:32651"
    model = register(env)
    first_id = submit(env, model)
    executor = worker(env, Containers())
    assert asyncio.run(executor.run_once())

    original = env.source.read_bytes()
    with rasterio.Env(GDAL_TIFF_INTERNAL_MASK=False), rasterio.open(env.source, "r+") as source:
        valid = np.full(source.shape, 255, dtype=np.uint8)
        valid[3, 4] = 0
        source.write_mask(valid)
    assert env.source.read_bytes() == original
    assert env.source.with_suffix(".tif.msk").is_file()

    new_id = submit(env, model)
    assert new_id != first_id
    assert submit(env, model) == new_id
    assert asyncio.run(executor.run_once())
    assert not asyncio.run(executor.run_once())
    with rasterio.open(env.root / "results" / new_id / "valid_mask.tif") as mask:
        assert mask.read(1)[3, 4] == 0
        assert mask.read(1)[3, 5] == 1
    reused = env.client.post(RESULTS, json={"image_id": env.image_id, "model_id": model["model_id"]})
    assert reused.status_code == 200, reused.text
    assert reused.json()["data"]["result_id"] == new_id


def test_missing_mask_is_reported_without_rewriting_known_classification(inference_env, monkeypatch):
    env = inference_env
    with rasterio.open(env.source, "r+") as source:
        source.crs = "EPSG:4326"
        source.transform = rasterio.transform.from_origin(121, 32, 0.00001, 0.00001)
    model = register(env)
    result_id = submit(env, model)
    executor = worker(env, Containers())
    assert asyncio.run(executor.run_once())
    path = f"{RESULTS}/{result_id}"
    saved = env.client.get(path).json()["data"]
    assert saved["class_area_m2"][1] > 0
    mask_path = env.root / "results" / result_id / "valid_mask.tif"
    original_open = type(mask_path).open

    def denied_open(path, *args, **kwargs):
        if path == mask_path:
            raise PermissionError("temporary storage denial")
        return original_open(path, *args, **kwargs)

    with monkeypatch.context() as temporary:
        temporary.setattr(type(mask_path), "open", denied_open)
        unreadable = env.client.get(path).json()["data"]
        assert unreadable["artifact_check"] == {"status": "UNREADABLE", "missing": []}
        assert unreadable["class_area_m2"] == saved["class_area_m2"]
        blocked = env.client.post(RESULTS, json={"image_id": env.image_id, "model_id": model["model_id"]})
        assert blocked.status_code == 409, blocked.text
    mask_path.unlink()
    for endpoint in (path, f"{RESULTS}/history/{result_id}"):
        response = env.client.get(endpoint)
        assert response.status_code == 200, response.text
        data = response.json()["data"]
        assert data["status"] == "SUCCEEDED"
        assert data["artifact_check"] == {"status": "MISSING", "missing": ["valid_mask.tif"]}
        assert data["class_area_m2"] == saved["class_area_m2"]
        assert data["completed_at"] == saved["completed_at"]
    assert not asyncio.run(executor.run_once())


def test_explicit_repair_keeps_the_undamaged_raster_and_original_record(inference_env):
    env = inference_env
    model = register(env)
    original = submit(env, model)
    containers = Containers()
    executor = worker(env, containers)
    assert asyncio.run(executor.run_once())
    path = f"{RESULTS}/{original}"
    saved = env.client.get(path).json()["data"]
    directory = env.root / "results" / original
    classes = directory / "classes.tif"
    before = (classes.read_bytes(), classes.stat().st_mtime_ns)
    (directory / "valid_mask.tif").unlink()

    repaired = env.client.post(RESULTS, json={
        "image_id": env.image_id, "model_id": model["model_id"], "repair_result_id": original,
    })
    assert repaired.status_code == 202, repaired.text
    new_id = repaired.json()["data"]["result_id"]
    assert new_id != original
    assert asyncio.run(executor.run_once())
    assert not asyncio.run(executor.run_once())
    assert len(containers.used_devices) == 2
    assert (classes.read_bytes(), classes.stat().st_mtime_ns) == before
    assert sorted(file.name for file in (env.root / "results" / new_id).glob("*.tif")) == ["valid_mask.tif"]
    after = env.client.get(path).json()["data"]
    assert after["artifact_check"] == {"status": "AVAILABLE", "missing": []}
    assert after["completed_at"] == saved["completed_at"]


def test_repeat_submission_reads_missing_area_outside_the_model_lock(inference_env, monkeypatch):
    from services.identification import submissions

    env = inference_env
    with rasterio.open(env.source, "r+") as source:
        source.crs = "EPSG:4326"
        source.transform = rasterio.transform.from_origin(121, 32, 0.00001, 0.00001)
    model = register(env)
    result_id = submit(env, model)
    executor = worker(env, Containers())
    assert asyncio.run(executor.run_once())
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE classification_results SET area_status='NOT_COMPUTED', class_area_m2=NULL WHERE id=%s", (result_id,))
    reached_scan, finish_scan = Event(), Event()
    summarize = submissions.summarize_classification_area_m2

    def paused_area_scan(classes_path, mask_path):
        reached_scan.set()
        assert finish_scan.wait(10)
        return summarize(classes_path, mask_path)

    monkeypatch.setattr(submissions, "summarize_classification_area_m2", paused_area_scan)
    payload = {"image_id": env.image_id, "model_id": model["model_id"]}
    with ThreadPoolExecutor(max_workers=1) as pool:
        submitted = pool.submit(env.client.post, RESULTS, json=payload)
        try:
            assert reached_scan.wait(8)
            with env.connection.cursor() as cursor:
                cursor.execute("SELECT id FROM system_models WHERE id=%s FOR UPDATE NOWAIT", (model["model_id"],))
                assert cursor.fetchone() == (model["model_id"],)
        finally:
            finish_scan.set()
        response = submitted.result(10)
    assert response.status_code == 200, response.text
    assert response.json()["data"]["result_id"] == result_id
    detail = env.client.get(f"{RESULTS}/{result_id}").json()["data"]
    assert detail["area_status"] == "SUCCEEDED"
    assert detail["class_area_m2"][1] > 0
    assert not asyncio.run(executor.run_once())


def _seed_legacy_result(env, *, status, model_id=11):
    result_id = uuid4().hex
    with rasterio.open(env.source, "r+") as source:
        source.crs = "EPSG:4326"
        source.transform = rasterio.transform.from_origin(121, 32, 0.00001, 0.00001)
    identity = ResultIdentity(
        user_id=env.user.id,
        image_content_sha256=hashlib.sha256(env.source.read_bytes()).hexdigest(),
        weight_content_sha256=hashlib.sha256(b"historical weight").hexdigest(),
        inference_parameters=inference_parameters(),
    )
    with rasterio.open(env.source) as source:
        grid = RasterGrid(source.width, source.height, source.crs, source.transform)
        valid = (source.read_masks(1) > 0).astype(np.uint8)
        bounds = source.bounds
    files = write_classification_result(env.root / "results", result_id, grid, valid, valid)
    snapshot = {
        "image": {"id": env.image_id, "name": "计算时影像"},
        "model": {"id": model_id, "name": "旧识别模型"},
    }
    with env.connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO classification_results (
                id, user_id, source_image_id, source_snapshot, status, identity_sha256,
                image_content_sha256, weight_content_sha256, inference_parameters,
                classification_scheme_version, pipeline_version, grid_policy_version,
                started_at, heartbeat_at, lease_expires_at, lease_owner, created_at,
                completed_at, classes_path, valid_mask_path, crs, transform, raster_width,
                raster_height, resolution, bounds
            ) VALUES (
                %s, %s, %s, %s::json, %s, %s, %s, %s, %s::json, %s, %s, %s,
                NOW() - INTERVAL '1 day', NOW() - INTERVAL '1 day', NOW() - INTERVAL '1 day',
                'legacy-test', NOW(), CASE WHEN %s = 'SUCCEEDED' THEN NOW() END,
                %s, %s, %s, %s::json, %s, %s, %s::json, %s::json
            )
            """,
            (result_id, env.user.id, env.image_id, json.dumps(snapshot), status, identity.sha256(),
             identity.image_content_sha256, identity.weight_content_sha256,
             json.dumps(dict(identity.inference_parameters)), identity.classification_scheme_version,
             identity.pipeline_version, identity.grid_policy_version, status,
             str(files.classes_path), str(files.valid_mask_path), str(grid.crs),
             json.dumps(list(grid.transform)[:6]), grid.width, grid.height,
             json.dumps([grid.transform.a, -grid.transform.e]), json.dumps(list(bounds))),
        )
    return result_id


def test_postgres_identification_history_bounds_model_queries_per_page(inference_env, monkeypatch):
    from services.model import availability

    env = inference_env
    snapshots = []
    for version in ("1.0.0", "2.0.0", "3.0.0"):
        model = register(env, version=version)
        snapshots.append({
            "image": {"id": env.image_id, "name": "保存时影像"},
            "model": {
                "id": model["model_id"],
                "name": f"保存时模型 {version}",
                "version_id": model["version_id"],
                "version": version,
            },
        })
    history_sources = [snapshots[index] for index in (0, 1, 2, 0, 1, 2, 0, 1)]
    with env.connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO classification_results (
                id, user_id, source_image_id, source_snapshot, status, identity_sha256,
                image_content_sha256, weight_content_sha256, inference_parameters,
                classification_scheme_version, pipeline_version, grid_policy_version,
                started_at, heartbeat_at, lease_owner, completed_at, created_at
            )
            SELECT lpad(i::text, 32, '0'), %s, %s, (%s::json[])[i], 'SUCCEEDED', lpad(i::text, 64, '0'),
                   repeat('a', 64), repeat('b', 64), '{}', 'land-cover-6/v1', 'fixture', 'native-v1',
                   now(), now(), 'history-test', now(), now()
            FROM generate_series(1, 8) AS pages(i)
            """,
            (env.user.id, env.image_id, [json.dumps(source) for source in history_sources]),
        )

    env.user.is_admin = False
    model_queries = []
    inspected_versions = []
    check_assets = availability.check_model_version_assets

    def count_asset_checks(version, store):
        inspected_versions.append(version.id)
        return check_assets(version, store)

    monkeypatch.setattr(availability, "check_model_version_assets", count_asset_checks)

    def count_model_queries(conn, cursor, statement, parameters, context, executemany):
        if re.search(r"\b(system_models|system_model_versions)\b", statement, re.IGNORECASE):
            model_queries.append(statement)

    engine = env.sessions.kw["bind"].sync_engine
    event.listen(engine, "before_cursor_execute", count_model_queries)
    try:
        for page, size, expected in [(1, 1, [8]), (1, 8, list(range(8, 0, -1))), (2, 3, [5, 4, 3])]:
            model_queries.clear()
            inspected_versions.clear()
            response = env.client.get(f"{RESULTS}/history", params={"page": page, "page_size": size})
            assert response.status_code == 200, response.text
            data = response.json()["data"]
            assert (data["page"], data["page_size"], data["total"]) == (page, size, 8)
            assert [item["result_id"] for item in data["items"]] == [f"{index:032d}" for index in expected]
            assert [item["source"] for item in data["items"]] == [history_sources[index - 1] for index in expected]
            assert all(item["model_available"] for item in data["items"])
            assert all(item["model"]["status"] == "CURRENT" for item in data["items"])
            assert sorted(inspected_versions) == sorted({history_sources[index - 1]["model"]["version_id"] for index in expected})
            assert 0 < len(model_queries) <= 2, f"{size} 条记录发出了 {len(model_queries)} 次模型查询"

        retained, offline, unavailable = [source["model"] for source in snapshots]
        with env.connection.cursor() as cursor:
            cursor.execute("UPDATE system_models SET production_version_id=NULL WHERE id=%s", (retained["id"],))
            cursor.execute("UPDATE system_model_versions SET status='OFFLINE' WHERE id=%s", (offline["version_id"],))
            cursor.execute("SELECT storage_key FROM system_model_versions WHERE id=%s", (unavailable["version_id"],))
            storage_key, = cursor.fetchone()
        env.store.remove(storage_key)
        model_queries.clear()
        inspected_versions.clear()
        history = env.client.get(f"{RESULTS}/history").json()["data"]["items"]
        assert {item["model"]["version_id"]: item["model"]["status"] for item in history} == {
            retained["version_id"]: "RETAINED", offline["version_id"]: "OFFLINE", unavailable["version_id"]: "UNAVAILABLE",
        }
        assert sorted(inspected_versions) == sorted([retained["version_id"], unavailable["version_id"]])
        assert 0 < len(model_queries) <= 2
        switch_owner(env)
        for is_admin in (False, True):
            env.user.is_admin = is_admin
            model_queries.clear()
            response = env.client.get(f"{RESULTS}/history")
            assert response.status_code == 200, response.text
            assert response.json()["data"] == {"items": [], "total": 0, "page": 1, "page_size": 20}
            assert model_queries == []
    finally:
        event.remove(engine, "before_cursor_execute", count_model_queries)


def test_postgres_retired_model_history_is_owner_scoped_and_keeps_exports(inference_env):
    env = inference_env
    model_id = register(env)["model_id"]
    result_id = _seed_legacy_result(env, status="SUCCEEDED", model_id=model_id)
    params = {"image_id": env.image_id, "model_id": model_id}
    assert env.client.get(RESULTS + "/resolve", params=params).status_code == 404

    detail = env.client.get(f"{RESULTS}/{result_id}")
    assert detail.status_code == 200, detail.text
    result = detail.json()["data"]
    assert "task_status" not in result
    assert result["source_model_id"] is None
    assert result["model_available"] is False
    assert result["source"]["model"] == {"id": model_id, "name": "旧识别模型"}
    history = env.client.get(f"{RESULTS}/history/{result_id}")
    assert history.status_code == 200, history.text
    assert history.json()["data"]["render_status"] == "AVAILABLE"
    areas = env.client.post(f"{RESULTS}/{result_id}/areas", params={"identity_sha256": result["identity_sha256"]})
    assert areas.status_code == 200, areas.text
    assert areas.json()["data"]["class_area_m2"][1] > 0
    assert download_product(env, vector_request("identification", result_id)).status_code == 200

    repair = env.client.post(RESULTS, json={**params, "repair_result_id": result_id})
    assert repair.status_code == 409, repair.text
    assert env.client.get(f"{RESULTS}/history").json()["data"]["total"] == 1
    with env.connection.cursor() as cursor:
        cursor.execute(
            "SELECT (SELECT count(*) FROM classification_results), (SELECT count(*) FROM inference_jobs)"
        )
        assert cursor.fetchone() == (1, 0)

    switch_owner(env)
    for is_admin in (False, True):
        env.user.is_admin = is_admin
        assert env.client.get(f"{RESULTS}/history").json()["data"]["total"] == 0
        assert env.client.get(f"{RESULTS}/{result_id}").status_code == 404
        assert env.client.get(f"{RESULTS}/history/{result_id}").status_code == 404
        assert env.client.get(VECTOR_URL, params=vector_request("identification", result_id)).status_code == 404


def test_postgres_startup_recovery_only_expires_legacy_processing_without_a_job(inference_env):  # noqa: F811
    env = inference_env
    legacy_id = _seed_legacy_result(env, status="PROCESSING")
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
    assert expired["failure_detail"] == "地物识别已中断，可以重新提交识别任务"
    queued = env.client.get(f"{RESULTS}/{queued_id}").json()["data"]
    assert (queued["status"], queued["task_status"]) == ("PROCESSING", "QUEUED")


def test_postgres_account_closure_can_win_before_identification_file_recheck(inference_env, monkeypatch):
    env = inference_env
    monkeypatch.setattr(storage, "IMAGE_DIR", env.root)
    model = register(env)
    hashed, resume = pause_input_preparation(monkeypatch, env.source, before_file_recheck=True)
    payload = {"image_id": env.image_id, "model_id": model["model_id"]}
    with ThreadPoolExecutor(max_workers=2) as requests:
        submission = requests.submit(env.client.post, RESULTS, json=payload)
        try:
            assert hashed.wait(10)
            closure = requests.submit(env.client.delete, "/api/users/deleteUser").result(timeout=5)
            assert closure.status_code == 200, closure.text
        finally:
            resume.set()
        rejected = submission.result(timeout=10)

    assert rejected.status_code == 422, rejected.text
    assert rejected.json()["message"] == "系统无法读取已保存的影像源文件，请联系开发人员"
    assert not asyncio.run(worker(env, Containers()).run_once())


def test_postgres_area_scan_blocks_account_closure_without_queuing_inference(inference_env, monkeypatch):
    from services.identification import raster

    env = inference_env
    monkeypatch.setattr(storage, "IMAGE_DIR", env.root)
    result_id = _seed_legacy_result(env, status="SUCCEEDED")
    result = env.client.get(f"{RESULTS}/{result_id}").json()["data"]
    scan_started, resume = Event(), Event()
    summarize = raster.summarize_classification_area_m2

    def slow_scan(*args):
        scan_started.set()
        assert resume.wait(10)
        return summarize(*args)

    monkeypatch.setattr(raster, "summarize_classification_area_m2", slow_scan)
    with ThreadPoolExecutor(max_workers=2) as requests:
        areas = requests.submit(env.client.post, f"{RESULTS}/{result_id}/areas", params={
            "identity_sha256": result["identity_sha256"],
        })
        try:
            assert scan_started.wait(10)
            closure = requests.submit(env.client.delete, "/api/users/deleteUser").result(timeout=5)
            assert closure.status_code == 409, closure.text
        finally:
            resume.set()
        calculated = areas.result(timeout=10)

    assert calculated.status_code == 200, calculated.text
    assert calculated.json()["data"]["class_area_m2"][1] > 0
    assert not asyncio.run(worker(env, Containers()).run_once())
    assert env.client.delete("/api/users/deleteUser").status_code == 200


def test_area_scan_does_not_write_after_the_mask_is_repaired(inference_env, monkeypatch):
    from services.identification import raster

    env = inference_env
    result_id = _seed_legacy_result(env, status="SUCCEEDED")
    route = f"{RESULTS}/{result_id}"
    result = env.client.get(route).json()["data"]
    scan_finished, resume = Event(), Event()
    summarize = raster.summarize_classification_area_m2

    def pause_before_saving(*args):
        areas = summarize(*args)
        scan_finished.set()
        assert resume.wait(10)
        return areas

    parameters = {"identity_sha256": result["identity_sha256"]}
    with monkeypatch.context() as paused:
        paused.setattr(raster, "summarize_classification_area_m2", pause_before_saving)
        with ThreadPoolExecutor(max_workers=1) as requests:
            pending = requests.submit(env.client.post, f"{route}/areas", params=parameters)
            try:
                assert scan_finished.wait(10)
                with env.connection.cursor() as cursor:
                    cursor.execute("SELECT valid_mask_path FROM classification_results WHERE id=%s", (result_id,))
                    original_mask = Path(cursor.fetchone()[0])
                    repaired = original_mask.parent.with_name("repaired") / original_mask.name
                    repaired.parent.mkdir()
                    repaired.write_bytes(original_mask.read_bytes())
                    cursor.execute(
                        "UPDATE classification_results SET valid_mask_path=%s WHERE id=%s", (str(repaired), result_id),
                    )
            finally:
                resume.set()
            rejected = pending.result(timeout=10)

    assert rejected.status_code == 409, rejected.text
    assert env.client.get(route).json()["data"]["area_status"] == "NOT_COMPUTED"
    recalculated = env.client.post(f"{route}/areas", params=parameters)
    assert recalculated.status_code == 200, recalculated.text
    assert recalculated.json()["data"]["class_area_m2"][1] > 0
