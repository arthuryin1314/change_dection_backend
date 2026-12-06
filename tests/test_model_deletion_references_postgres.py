import os
from pathlib import Path
from uuid import uuid4

import pytest
from psycopg2.extras import Json

from tests.test_inference_worker import register, submit
from tests.worker_fixtures import gpu_package
from utils.get_user_by_token import get_current_user
from utils.jwt_utils import create_access_token


pytest_plugins = ("tests.test_inference_worker",)
pytestmark = pytest.mark.skipif(os.environ.get("RUN_POSTGRES_INTEGRATION") != "1", reason="需要隔离 PostgreSQL")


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


def _account(user_id, username, phone, **records):
    return {
        "user_id": user_id, "is_self": username is None, "username": username, "phone": phone,
        "records": [{"record_type": record_type, "count": count} for record_type, count in sorted(records.items())],
    }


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
    assert (original["task_status"], original["failure"], original["failure_detail"]) == ("TIMEOUT", failure, detail)
    assert env.client.get(f"/api/identification-results/history/{completed}").status_code == 404
    env.user.id = other
    assert env.client.get(completed_path).status_code == 404
    env.user.id = owner

    blocked = env.client.delete(protected_path)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["data"]["versions"][0]["accounts"] == [
        _account(owner, None, None, identification_cleanup_pending=1, identification_history=1,
                 identification_retry=1, identification_task=1),
    ]


def test_model_delete_reports_versions_account_identity_and_distinct_reference_types(inference_env):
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
        admin = _create_user(cursor, "Test-account", "13900139000", admin=True)
        first = _identification(cursor, viewer, v1, "SUCCEEDED")
        second_result = _identification(cursor, viewer, v1, "SUCCEEDED")
        _comparison(cursor, viewer, (first, second_result), v1, "SUCCEEDED")
        _identification(cursor, ordinary, v1, "QUEUED", cleaned=False)
        _identification(cursor, ordinary, v1, "RUNNING", cleaned=False)
        _identification(cursor, ordinary, v2, "SUCCEEDED")
        _identification(cursor, admin, v2, "FAILED", cleaned=False)
        _identification(cursor, admin, None, "FAILED")
        _binary_change(cursor, admin, binary["version_id"], "SUCCEEDED")
        _binary_change(cursor, admin, binary["version_id"], "FAILED")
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
            _account(viewer, None, None, classification_comparison_history=1, identification_history=2),
            _account(ordinary, "test-account", "13800138000", identification_task=2),
        ], "system_records": []},
        {"version_id": v2, "version": "2.0.0", "accounts": [
            _account(ordinary, "test-account", "13800138000", identification_history=1),
            _account(admin, "Test-account", "13900139000", identification_cleanup_pending=1),
        ], "system_records": [{"record_type": "build_cleanup_pending", "count": 1}]},
    ]}
    response = env.client.delete(f"/api/models/{binary['model_id']}", headers=_headers(viewer))
    assert response.status_code == 409, response.text
    assert response.json()["data"] == {"error_code": "MODEL_DELETE_REFERENCED", "versions": [
        {"version_id": binary["version_id"], "version": "1.0.0", "accounts": [
            _account(viewer, None, None, binary_change_cleanup_pending=1),
            _account(admin, "Test-account", "13900139000", binary_change_failed=1, binary_change_history=1),
        ], "system_records": []},
    ]}
    assert {path.name for path in env.store.root.iterdir()} == private_assets
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM inference_jobs")
        assert cursor.fetchone() == (10,)
        cursor.execute("SELECT count(*) FROM change_results")
        assert cursor.fetchone() == (1,)
        cursor.execute("SELECT count(*) FROM model_build_attempts")
        assert cursor.fetchone() == (2,)
