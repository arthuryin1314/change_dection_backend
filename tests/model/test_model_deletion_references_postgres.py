import asyncio
import shutil
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from uuid import uuid4

import pytest
import rasterio
from psycopg2.errors import CheckViolation
from psycopg2.extras import Json

from model_worker.runtime import RuntimeFailure
from services.image import storage
from services.model.builds import begin_validation, claim_build, publish_build
from tests.support.accounts import confirm_account_closure
from tests.support.inference import Containers, register, submit, worker
from tests.support.worker_fixtures import GPU_IMAGE, gpu_package
from utils.security.get_user_by_token import get_current_user
from utils.security.jwt_utils import create_access_token
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


def _headers(user_id):
    return {"Authorization": f"Bearer {create_access_token(user_id)}"}


def _create_user(cursor, name, phone, *, admin=False):
    cursor.execute(
        "INSERT INTO user_info (username, phone, password, is_admin) VALUES (%s, %s, 'unused', %s) RETURNING id",
        (name, phone, admin),
    )
    return cursor.fetchone()[0]


def _identification(cursor, owner, version_id, status, *, cleaned=True):
    result_id = uuid4().hex
    result_status = "PROCESSING" if status in ("RUNNING", "QUEUED") else status
    cursor.execute("""
        INSERT INTO classification_results
            (id, user_id, identity_sha256, image_content_sha256, weight_content_sha256, inference_parameters,
             classification_scheme_version, pipeline_version, grid_policy_version, status,
             lease_owner, started_at, heartbeat_at, created_at)
        VALUES (%s, %s, %s, 'image', 'weight', '{}', '1', '1', '1', %s, 'test', now(), now(), now())
    """, (result_id, owner, uuid4().hex, result_status))
    cursor.execute("""
        INSERT INTO inference_jobs (id, result_id, version_id, image_path, status, finished_at)
        VALUES (%s, %s, %s, 'source.tif', %s, CASE WHEN %s THEN now() END)
    """, (uuid4().hex, result_id, version_id, status, cleaned))
    return result_id


def _comparison(cursor, owner, source_ids, version_id, status):
    cursor.execute("""
        INSERT INTO change_results
            (user_id, request_id, calculation_version, grid_policy_version, submitted_inputs, status, phase,
             lease_owner, started_at, heartbeat_at, created_at, before_result_id, after_result_id)
        VALUES (%s, %s, '1', '1', %s, %s, %s, 'test', now(), now(), now(), %s, %s)
    """, (owner, str(uuid4()), Json({"model": {"version_id": version_id}}), status, status, *source_ids))


def _binary_change(cursor, owner, version_id, status, *, cleaned=True):
    result_id = uuid4().hex
    cursor.execute("""
        INSERT INTO binary_change_results (id, user_id, identity_sha256, inputs, model)
        VALUES (%s, %s, %s, '[]', %s)
    """, (result_id, owner, uuid4().hex, Json({"version_id": version_id})))
    cursor.execute("""
        INSERT INTO inference_jobs (id, binary_result_id, version_id, image_path, status, finished_at)
        VALUES (%s, %s, %s, 'source.tif', %s, CASE WHEN %s THEN now() END)
    """, (uuid4().hex, result_id, version_id, status, cleaned))
    return result_id


def _account(scope, **records):
    return {
        "scope": scope,
        "records": [
            {"record_type": record_type, "count": count} if isinstance(count, int) else
            {"record_type": record_type, "count": count[0], "status": count[1]}
            for record_type, count in sorted(records.items())
        ],
    }


def test_shared_validation_finishes_after_uploader_closes_account(inference_env, monkeypatch):
    env = inference_env
    monkeypatch.setattr(storage, "IMAGE_DIR", env.root)
    env.client.app.dependency_overrides.pop(get_current_user)
    uploader_headers = _headers(env.user.id)
    response = env.client.post("/api/models/upload", data={
        "model_name": "独立于上传人的共享验证", "submission_id": str(uuid4()),
    }, headers=uploader_headers, files={"file": ("model.zip", gpu_package("success"), "application/zip")})
    assert response.status_code == 200, response.text
    model = response.json()["data"]
    url = f"/api/models/{model['model_id']}"
    version_id = model["version_id"]
    submission_id = model["submission_id"]
    employee_source = env.root / "employee.tif"
    employee_source.write_bytes(env.source.read_bytes())
    with env.connection.cursor() as cursor:
        another_admin = _create_user(cursor, "second-admin", "13800138001", admin=True)
        employee = _create_user(cursor, "employee", "13800138002")
        cursor.execute("INSERT INTO images (user_id, image_name, img_path) VALUES (%s, %s, %s) RETURNING id",
                       (employee, "员工影像", str(employee_source)))
        employee_image = cursor.fetchone()[0]

    async def validate_after_closure():
        async with env.sessions() as db:
            claimed = await claim_build(db)
            assert claimed is not None
            version, attempt, _, _ = claimed
            assert version.id == version_id
            await begin_validation(db, version, attempt, GPU_IMAGE, "")

            blocked = await asyncio.to_thread(env.client.delete, url, headers=_headers(another_admin))
            assert blocked.status_code == 409, blocked.text
            assert blocked.json()["data"]["versions"] == [{
                "version_id": version_id, "version": "1.0.0", "accounts": [],
                "system_records": [{"record_type": "version_processing", "count": 1}],
            }]
            closed = await asyncio.to_thread(confirm_account_closure, env.client, headers=uploader_headers)
            assert closed.status_code == 200, closed.text
            await publish_build(db, version, attempt, digest=GPU_IMAGE, result={}, logs="")

    asyncio.run(validate_after_closure())
    assert env.client.get(f"/api/models/uploads/{submission_id}", headers=_headers(another_admin)).status_code == 404
    version_url = f"{url}/versions/{version_id}"
    assert env.client.post(f"{version_url}/production", headers=_headers(another_admin)).status_code == 200
    employee_version = env.client.get(version_url, headers=_headers(employee))
    assert employee_version.status_code == 200, employee_version.text
    assert employee_version.json()["data"]["status"] == "AVAILABLE"
    assert env.client.delete(url, headers=_headers(employee)).status_code == 403
    accepted = env.client.post("/api/identification-results", headers=_headers(employee), json={
        "model_id": model["model_id"], "image_id": employee_image,
    })
    assert accepted.status_code == 202, accepted.text
    blocked = env.client.delete(url, headers=_headers(another_admin))
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["data"]["versions"][0]["accounts"] == [
        _account("ordinary_users", identification_task=(1, "QUEUED")),
    ]


@pytest.mark.parametrize("inference_env", ["orm"], indirect=True)
def test_binary_change_migration_replays_after_finished_identification_jobs_release_their_version(inference_env):
    env = inference_env
    model = register(env)
    with env.connection.cursor() as cursor:
        released = _identification(cursor, env.user.id, None, "FAILED")
        pinned = _identification(cursor, env.user.id, model["version_id"], "FAILED", cleaned=False)
        migration = Path("migrations/014_binary_change_tasks.sql").read_text(encoding="utf-8")
        for _ in range(2):
            cursor.execute(migration)
        cursor.execute("SELECT result_id, version_id, finished_at IS NOT NULL FROM inference_jobs")
        assert {job: (version, cleaned) for job, version, cleaned in cursor} == {
            released: (None, True), pinned: (model["version_id"], False),
        }
        with pytest.raises(CheckViolation):
            cursor.execute("UPDATE inference_jobs SET version_id=NULL WHERE result_id=%s", (pinned,))


@pytest.mark.parametrize("inference_env", ["migration_014"], indirect=True)
def test_migration_releases_finished_legacy_identifications_and_keeps_other_version_references(inference_env):
    env = inference_env
    deletable, protected = register(env), register(env)
    deletable_path = f"/api/models/{deletable['model_id']}"
    protected_path = f"/api/models/{protected['model_id']}"
    completed = submit(env, deletable)
    completed_path = f"/api/identification-results/{completed}"
    failure = {"code": "TIMEOUT", "message": "推理容器超过运行时限"}
    detail = "TIMEOUT: 推理容器超过运行时限"
    owner = env.user.id
    with env.connection.cursor() as cursor:
        other = _create_user(cursor, "another-owner", "13900139001")
        cursor.execute("UPDATE classification_results SET status='FAILED', failure_detail=%s WHERE id=%s",
                       (detail, completed))
        cursor.execute("UPDATE inference_jobs SET status='TIMEOUT', failure=%s, finished_at=now() WHERE result_id=%s",
                       (Json(failure), completed))
        version = protected["version_id"]
        _identification(cursor, owner, version, "FAILED")
        _identification(cursor, owner, version, "FAILED", cleaned=False)
        _identification(cursor, owner, version, "RUNNING", cleaned=False)
        _identification(cursor, owner, version, "SUCCEEDED")
        invalidated = _identification(cursor, owner, version, "SUCCEEDED")
        cursor.execute("UPDATE classification_results SET status='FAILED' WHERE id=%s", (invalidated,))
    assert env.client.delete(deletable_path).status_code == 409

    with env.connection.cursor() as cursor:
        cursor.execute(Path("migrations/015_release_finished_identification_jobs.sql").read_text(encoding="utf-8"))
    deleted = env.client.delete(deletable_path)
    assert deleted.status_code == 200, deleted.text
    original = env.client.get(completed_path).json()["data"]
    message = "地物识别超时，请稍后重新识别"
    assert (original["task_status"], original["failure"], original["failure_detail"]) == (
        "TIMEOUT", {"code": "TIMEOUT", "message": message}, message,
    )
    assert env.client.get(f"/api/identification-results/history/{completed}").status_code == 404
    env.user.id = other
    assert env.client.get(completed_path).status_code == 404
    env.user.id = owner

    blocked = env.client.delete(protected_path)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["data"]["versions"][0]["accounts"] == [
        _account("self", identification_cleanup_pending=1, identification_history=1,
                 identification_retry=1, identification_task=(1, "RUNNING")),
    ]


def test_model_delete_reports_version_reference_totals_without_account_identity(inference_env):
    env = inference_env
    original = register(env)
    second = env.client.post("/api/models/upload", data={"model_id": original["model_id"]},
                             files={"file": ("v2.zip", gpu_package(version="2.0.0"), "application/zip")}).json()["data"]
    binary = register(env, paired=True)
    model_id, v1, v2 = original["model_id"], original["version_id"], second["version_id"]
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='OFFLINE' WHERE id IN (%s, %s)", (v1, v2))
        viewer = env.user.id
        ordinary = _create_user(cursor, "test-account", "13800138000")
        another = _create_user(cursor, "other-user", "13800138001")
        admin = _create_user(cursor, "Test-account", "13900139000", admin=True)
        another_admin = _create_user(cursor, "other-admin", "13900139001", admin=True)
        first = _identification(cursor, viewer, v1, "SUCCEEDED")
        second_result = _identification(cursor, viewer, v1, "SUCCEEDED")
        _comparison(cursor, viewer, (first, second_result), v1, "SUCCEEDED")
        _identification(cursor, ordinary, v1, "QUEUED", cleaned=False)
        _identification(cursor, another, v1, "RUNNING", cleaned=False)
        _identification(cursor, ordinary, v2, "SUCCEEDED")
        _identification(cursor, another, v2, "SUCCEEDED")
        _identification(cursor, admin, v2, "FAILED", cleaned=False)
        _identification(cursor, admin, None, "FAILED")
        uncleaned = _binary_change(cursor, admin, binary["version_id"], "SUCCEEDED", cleaned=False)
        cursor.execute("UPDATE binary_change_results SET succeeded_at=now() WHERE id=%s", (uncleaned,))
        later_failed = _binary_change(cursor, another_admin, binary["version_id"], "SUCCEEDED")
        cursor.execute("UPDATE binary_change_results SET succeeded_at=now() WHERE id=%s", (later_failed,))
        cursor.execute("UPDATE inference_jobs SET status='FAILED', version_id=NULL WHERE binary_result_id=%s", (later_failed,))
        _binary_change(cursor, admin, None, "FAILED")
        _binary_change(cursor, viewer, binary["version_id"], "TIMEOUT", cleaned=False)
        cursor.execute("INSERT INTO model_build_attempts (version_id, stage, container_name, finished_at) VALUES "
                       "(%s, 'FAILED', 'pending', NULL), (%s, 'AVAILABLE', 'finished', now())", (v2, v1))
    private_assets = {path.name for path in env.store.root.iterdir()}
    env.client.app.dependency_overrides.pop(get_current_user)

    unauthorized = env.client.delete(f"/api/models/{model_id}", headers=_headers(ordinary))
    assert unauthorized.status_code == 403
    assert "13800138000" not in unauthorized.text and "13900139000" not in unauthorized.text
    catalog = env.client.get("/api/models/list", headers=_headers(ordinary))
    assert catalog.status_code == 200 and "13900139000" not in catalog.text

    response = env.client.delete(f"/api/models/{model_id}", headers=_headers(viewer))
    assert response.status_code == 409, response.text
    assert response.json()["data"] == {"error_code": "MODEL_DELETE_REFERENCED", "versions": [
        {"version_id": v1, "version": "1.0.0", "accounts": [
            _account("self", classification_comparison_history=1, identification_history=2),
            {"scope": "ordinary_users", "records": [
                {"record_type": "identification_task", "count": 1, "status": "QUEUED"},
                {"record_type": "identification_task", "count": 1, "status": "RUNNING"},
            ]},
        ], "system_records": []},
        {"version_id": v2, "version": "2.0.0", "accounts": [
            _account("ordinary_users", identification_history=2),
            _account("other_admins", identification_cleanup_pending=1),
        ], "system_records": [{"record_type": "build_cleanup_pending", "count": 1}]},
    ]}
    response = env.client.delete(f"/api/models/{binary['model_id']}", headers=_headers(viewer))
    assert response.status_code == 409, response.text
    assert response.json()["data"] == {"error_code": "MODEL_DELETE_REFERENCED", "versions": [
        {"version_id": binary["version_id"], "version": "1.0.0", "accounts": [
            _account("self", binary_change_cleanup_pending=1),
            _account("other_admins", binary_change_cleanup_pending=1, binary_change_history=2),
        ], "system_records": []},
    ]}
    assert {path.name for path in env.store.root.iterdir()} == private_assets
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM inference_jobs")
        assert cursor.fetchone() == (12,)
        cursor.execute("SELECT count(*) FROM change_results")
        assert cursor.fetchone() == (1,)
        cursor.execute("SELECT count(*) FROM model_build_attempts")
        assert cursor.fetchone() == (2,)


def test_model_delete_counts_shared_history_and_pending_cleanup_separately(inference_env, monkeypatch):
    env = inference_env
    with rasterio.open(env.source, "r+") as source:
        source.crs = "EPSG:4326"
        source.transform = rasterio.transform.from_origin(121, 32, 0.00001, 0.00001)
    model = register(env)
    model_path = f"/api/models/{model['model_id']}"
    first = submit(env, model)
    with env.connection.cursor() as cursor:
        cursor.execute(
            "INSERT INTO images (user_id, image_name, img_path) VALUES (%s, '同内容的第二条影像', %s) RETURNING id",
            (env.user.id, str(env.source)),
        )
        env.image_id, = cursor.fetchone()
    second = submit(env, model)
    assert second != first

    def assert_blocked(**counts):
        blocked = env.client.delete(model_path)
        assert blocked.status_code == 409, blocked.text
        assert blocked.json()["data"]["versions"] == [{
            "version_id": model["version_id"], "version": "1.0.0",
            "accounts": [_account("self", **counts)], "system_records": [],
        }]

    assert_blocked(identification_task=(1, "QUEUED"))
    runtime = Containers()
    consumer = worker(env, runtime)
    rmtree = shutil.rmtree

    def block_workspace_cleanup(path, *args, **kwargs):
        if Path(path).parent == consumer.work_root:
            raise PermissionError("测试工作目录仍被占用")
        return rmtree(path, *args, **kwargs)

    with monkeypatch.context() as cleanup:
        cleanup.setattr(shutil, "rmtree", block_workspace_cleanup)
        assert asyncio.run(consumer.run_once())
        assert_blocked(identification_cleanup_pending=1, identification_history=2)
    assert len(runtime.used_devices) == 1
    asyncio.run(consumer.recover())
    assert_blocked(identification_history=2)

    history = "/api/identification-results/history"
    for record in (first, second):
        preview = env.client.post(f"{history}/delete-preview", json={"result_ids": [record]})
        assert preview.status_code == 200, preview.text
        confirmation = env.client.post(f"{history}/delete-confirm", json={
            "confirmation_token": preview.json()["data"]["confirmation_token"],
        })
        assert confirmation.status_code == 200, confirmation.text
        assert confirmation.json()["data"] == {"deleted_ids": [record], "skipped": []}
        if record == first:
            retained = env.client.get(f"/api/identification-results/{second}")
            assert retained.status_code == 200, retained.text
            assert retained.json()["data"]["task_status"] == "SUCCEEDED"
            assert_blocked(identification_history=1)
    removed = env.client.delete(model_path)
    assert removed.status_code == 200, removed.text


def test_model_delete_keeps_both_versions_until_running_identification_finishes_cleanup(inference_env):
    class CleanupControlledContainers(Containers):
        cleanup_blocked = False

        def cleanup(self, name):
            if self.cleanup_blocked:
                raise PermissionError("测试容器仍未完成清理")
            super().cleanup(name)

    env = inference_env
    first = register(env)
    model_path = f"/api/models/{first['model_id']}"
    version_path = f"{model_path}/versions"
    upload = env.client.post("/api/models/upload", data={"model_id": first["model_id"]},
                             files={"file": ("v2.zip", gpu_package(version="2.0.0"), "application/zip")})
    assert upload.status_code == 200, upload.text
    v2 = upload.json()["data"]["version_id"]
    input_ids = []
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE id=%s", (GPU_IMAGE, v2))
        for value in (16, 17):
            path = env.root / f"input-{value}.tif"
            path.write_bytes(env.source.read_bytes())
            with rasterio.open(path, "r+") as image:
                pixels = image.read()
                pixels[:, 0, 0] = value
                image.write(pixels)
            cursor.execute("INSERT INTO images (user_id,image_name,img_path) VALUES (%s,%s,%s) RETURNING id",
                           (env.user.id, path.name, str(path)))
            input_ids.append(cursor.fetchone()[0])
    production = env.client.post(f"{version_path}/{v2}/production")
    assert production.status_code == 200, production.text

    runtime = CleanupControlledContainers()
    consumer = worker(env, runtime)
    success = submit(env, first)
    assert asyncio.run(consumer.run_once())
    runtime.failure = "NONZERO_EXIT"
    env.image_id, active_image_id = input_ids
    finished_failure = submit(env, first)
    assert asyncio.run(consumer.run_once())
    assert env.client.get(f"/api/identification-results/{finished_failure}").json()["data"]["task_status"] == "FAILED"
    env.image_id = active_image_id
    active = submit(env, first)

    def assert_blocked(*records):
        blocked = env.client.delete(model_path)
        assert blocked.status_code == 409, blocked.text
        assert blocked.json()["data"]["versions"] == [{
            "version_id": v2, "version": "2.0.0",
            "accounts": [{"scope": "self", "records": list(records)}],
            "system_records": [],
        }]

    runtime.started.clear()
    runtime.release.clear()
    runtime.cleanup_blocked = True
    active_record = {"record_type": "identification_task", "count": 1, "status": "RUNNING"}
    with ThreadPoolExecutor(max_workers=1) as pool:
        running = pool.submit(asyncio.run, consumer.run_once())
        try:
            assert runtime.started.wait(10)
            assert_blocked({"record_type": "identification_history", "count": 1}, active_record)
            history = "/api/identification-results/history"
            preview = env.client.post(f"{history}/delete-preview", json={"result_ids": [success]})
            assert preview.status_code == 200, preview.text
            confirmed = env.client.post(f"{history}/delete-confirm", json={
                "confirmation_token": preview.json()["data"]["confirmation_token"],
            })
            assert confirmed.status_code == 200, confirmed.text
            assert confirmed.json()["data"] == {"deleted_ids": [success], "skipped": []}
            assert_blocked(active_record)
        finally:
            runtime.release.set()
        with pytest.raises(RuntimeFailure, match="停止消费"):
            running.result(10)
    assert env.client.get(f"/api/identification-results/{active}").json()["data"]["task_status"] == "FAILED"
    assert_blocked({"record_type": "identification_cleanup_pending", "count": 1})
    versions = env.client.get(version_path).json()["data"]["items"]
    assert {version["id"] for version in versions} == {first["version_id"], v2}

    runtime.cleanup_blocked = False
    asyncio.run(consumer.recover())
    deleted = env.client.delete(model_path)
    assert deleted.status_code == 200, deleted.text
    assert env.client.get(version_path).status_code == 404
