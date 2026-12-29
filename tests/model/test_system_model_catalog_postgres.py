"""Exercise the migration and HTTP contract in a disposable PostgreSQL schema."""
import os

import psycopg2
import pytest

from tests.support.model_catalog import CATALOG_MIGRATION
from tests.support.postgres import POSTGRES_MARKS

pytestmark = POSTGRES_MARKS


def test_catalog_migration_keeps_legacy_data_available_for_the_retirement_guard(catalog):
    connection, _, _ = catalog
    with connection.cursor() as cursor:
        retirement = CATALOG_MIGRATION.with_name("029_retire_legacy_model_uploads.sql")
        with pytest.raises(psycopg2.errors.RaiseException, match="model_library"):
            cursor.execute(retirement.read_text(encoding="utf-8"))
        cursor.execute("ROLLBACK")
        cursor.execute("SELECT id, model_name FROM model_library")
        assert cursor.fetchone() == (10, "旧模型")
        cursor.execute("SELECT source_model_id, source_snapshot, classes_path FROM classification_results")
        assert cursor.fetchone() == (10, {"model": {"id": 10, "name": "历史模型名称"}}, "retained.tif")
        cursor.execute("SELECT source_model_id, before_snapshot, after_snapshot FROM change_results")
        assert cursor.fetchone() == (10, {"identity_sha256": "before"}, {"identity_sha256": "after"})
        cursor.execute("SELECT is_admin FROM user_info ORDER BY id")
        assert cursor.fetchall() == [(False,), (False,)]
        cursor.execute("SELECT count(*) FROM system_models")
        assert cursor.fetchone() == (0,)


def test_fresh_orm_catalog_generates_ids_and_accepts_production_version(catalog):
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session
    from models.Base import Base
    from models.system_models import ModelBuildAttempt, SystemModel, SystemModelVersion

    connection, client, _ = catalog
    with connection.cursor() as cursor:
        cursor.execute("SELECT current_schema()")
        schema = cursor.fetchone()[0]
        # Only these tables in the fixture's disposable schema are replaced.
        cursor.execute("DROP TABLE model_build_attempts, system_models, system_model_versions CASCADE")
    engine = create_engine(
        os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql+psycopg2://", 1),
        connect_args={"options": f"-csearch_path={schema}"},
    )
    try:
        Base.metadata.create_all(engine, tables=[SystemModel.__table__, SystemModelVersion.__table__, ModelBuildAttempt.__table__])
        with Session(engine) as session:
            model = SystemModel(model_name="自动建表模型", model_type="land-cover")
            session.add(model)
            session.flush()
            version = SystemModelVersion(
                model_id=model.id, version="v1", status="AVAILABLE", framework="PyTorch",
                input_description="RGB", code_config_sha256="a" * 64,
                weight_sha256="b" * 64, image_digest="sha256:" + "c" * 64,
            )
            session.add(version)
            session.flush()
            model.production_version_id = version.id
            session.commit()
            model_id, version_id = model.id, version.id
        item = client.get("/api/models/list").json()["data"]["items"][0]
        assert item["id"] == model_id
        assert item["production_version_id"] == version_id
        assert item["version"]["id"] == version_id
    finally:
        engine.dispose()


def test_catalog_is_global_and_filters_before_pagination(catalog):
    connection, client, user = catalog
    with connection.cursor() as cursor:
        cursor.execute("""
            INSERT INTO system_models (model_name, model_type, description, tags)
            VALUES ('土地 A', 'land-cover', '土地模型', '["测试"]'),
                   ('变化 B', 'change-detection', '双期模型', '[]'),
                   ('土地 C', 'land-cover', NULL, '[]');
        """)
    response = client.get("/api/models/list", params={"modelType": "land-cover", "pageSize": 1})
    assert response.status_code == 200
    data = response.json()["data"]
    assert data["total"] == 2
    assert len(data["items"]) == 1
    assert data["items"][0]["model_type"] == "land-cover"
    assert data["can_manage"] is False
    user.id = 2
    assert client.get("/api/models/list", params={"modelType": "land-cover", "pageSize": 1}).json()["data"] == data
    second = client.get("/api/models/list", params={"modelType": "land-cover", "pageSize": 1, "page": 2}).json()["data"]
    assert second["items"][0]["id"] != data["items"][0]["id"]
    filtered = client.get("/api/models/list", params={"keyword": "变化"}).json()["data"]
    assert filtered["total"] == 1
    assert filtered["items"][0]["model_name"] == "变化 B"


def seed_version(connection):
    with connection.cursor() as cursor:
        cursor.execute("INSERT INTO system_models (model_name, model_type) VALUES ('生产模型', 'land-cover') RETURNING id")
        model_id = cursor.fetchone()[0]
        cursor.execute("""
            INSERT INTO system_model_versions (
                model_id, version, status, framework, input_description, input_bands,
                resource_requirements, code_config_sha256, weight_sha256, image_digest
            ) VALUES (%s, 'v1', 'AVAILABLE', 'PyTorch', '单幅 RGB GeoTIFF', '[1,2,3]',
                      '{"cpu_cores":2,"memory_mb":4096,"gpu_count":1,"internal_path":"private"}',
                      %s, %s, %s) RETURNING id
        """, (model_id, "a" * 64, "b" * 64, "sha256:" + "c" * 64))
        version_id = cursor.fetchone()[0]
        cursor.execute("UPDATE system_models SET production_version_id=%s WHERE id=%s", (version_id, model_id))
    return model_id, version_id


def test_employee_catalog_and_version_lookup_only_expose_the_current_version(catalog):
    connection, client, user = catalog
    model_id, current = seed_version(connection)
    with connection.cursor() as cursor:
        cursor.execute("""
            INSERT INTO system_model_versions (
                model_id, version, status, framework, input_description, code_config_sha256, weight_sha256
            ) VALUES (%s, 'v2', 'VALIDATION_FAILED', 'private framework', 'private input', %s, %s)
            RETURNING id
        """, (model_id, "a" * 64, "b" * 64))
        failed = cursor.fetchone()[0]

    versions_url = f"/api/models/{model_id}/versions"
    expected = {
        "id": current, "version": "v1", "status": "AVAILABLE", "input_description": "单幅 RGB GeoTIFF",
        "input_bands": [1, 2, 3], "resource_requirements": {"cpu_cores": 2, "memory_mb": 4096, "gpu_count": 1},
        "availability": "UNAVAILABLE",
    }
    public = client.get("/api/models/list").json()["data"]["items"][0]
    assert public["version"] == expected
    assert "updated_at" not in public
    assert client.get(versions_url).json()["data"] == {"production_version_id": current, "items": [expected]}
    assert client.get(f"{versions_url}/{current}").json()["data"] == expected
    assert client.get(f"{versions_url}/{failed}").status_code == 404
    assert client.get(f"{versions_url}/{failed}/diagnostics").status_code == 403

    with connection.cursor() as cursor:
        cursor.execute("UPDATE system_models SET production_version_id=NULL WHERE id=%s", (model_id,))
    item = client.get("/api/models/list").json()["data"]["items"][0]
    assert item["version"] is None
    assert item["availability"] == "UNAVAILABLE"
    assert client.get(versions_url).json()["data"] == {"production_version_id": None, "items": []}
    assert client.get(f"{versions_url}/{current}").status_code == 404

    user.is_admin = True
    summaries = client.get(versions_url).json()["data"]["items"]
    assert [(item["id"], item["validation_status"], item["usage_status"], item["allowed_actions"]) for item in summaries] == [
        (failed, "FAILED", "INACTIVE", []),
        (current, "PASSED", "INACTIVE", ["set_current", "offline"]),
    ]
    assert client.get(f"{versions_url}/{failed}").json()["data"] == summaries[0]


def test_admin_edits_metadata_without_changing_version_or_exposing_assets(catalog):
    connection, client, user = catalog
    model_id, version_id = seed_version(connection)
    public = client.get("/api/models/list").json()["data"]["items"][0]
    assert public["version"] == {
        "id": version_id, "version": "v1", "status": "AVAILABLE",
        "input_description": "单幅 RGB GeoTIFF", "input_bands": [1, 2, 3],
        "resource_requirements": {"cpu_cores": 2, "memory_mb": 4096, "gpu_count": 1},
        "availability": "UNAVAILABLE",
    }
    assert public["business_capabilities"] == []
    assert "sha256" not in str(public)
    assert "private" not in str(public)
    payload = {"model_name": "新名称", "description": "", "tags": ["生产", "RGB"]}
    assert client.put(f"/api/models/{model_id}", json=payload).status_code == 403
    user.is_admin = True
    assert client.put(f"/api/models/{model_id}", json=payload).status_code == 200
    result = client.get("/api/models/list").json()["data"]
    assert result["can_manage"] is True
    updated = result["items"][0]
    assert updated["model_name"] == "新名称"
    assert updated["description"] == ""
    assert updated["tags"] == ["生产", "RGB"]
    assert {key: updated["version"][key] for key in public["version"]} == public["version"]
    assert updated["production_version_id"] == version_id
    with connection.cursor() as cursor:
        cursor.execute("SELECT code_config_sha256, weight_sha256, image_digest FROM system_model_versions WHERE id=%s", (version_id,))
        assert cursor.fetchone() == ("a" * 64, "b" * 64, "sha256:" + "c" * 64)


@pytest.mark.parametrize("field,value", [
    ("model_type", "change-detection"), ("production_version_id", 123),
    ("weight_sha256", "d" * 64), ("weight_file_path", "replacement.pth"),
    ("version", "v2"), ("user_id", 2),
])
def test_admin_cannot_mutate_identity_through_metadata_endpoint(catalog, field, value):
    connection, client, user = catalog
    model_id, _ = seed_version(connection)
    user.is_admin = True
    response = client.put(f"/api/models/{model_id}", json={
        "model_name": "新名称", "description": None, "tags": [], field: value,
    })
    assert response.status_code == 422
    assert client.get("/api/models/list").json()["data"]["items"][0]["model_name"] == "生产模型"


def test_migration_can_repeat_without_erasing_new_catalog_and_enforces_version_owner(catalog):
    connection, client, _ = catalog
    model_id, version_id = seed_version(connection)
    with connection.cursor() as cursor:
        cursor.execute(CATALOG_MIGRATION.read_text(encoding="utf-8"))
        cursor.execute("INSERT INTO system_models (model_name, model_type) VALUES ('另一模型', 'change-detection') RETURNING id")
        other_id = cursor.fetchone()[0]
        with pytest.raises(psycopg2.errors.ForeignKeyViolation):
            cursor.execute("UPDATE system_models SET production_version_id=%s WHERE id=%s", (version_id, other_id))
        with pytest.raises(psycopg2.errors.CheckViolation):
            cursor.execute("INSERT INTO system_models (model_name, model_type) VALUES ('非法类型', 'semantic_segmentation')")
        with pytest.raises(psycopg2.errors.UniqueViolation):
            cursor.execute("""
                INSERT INTO system_model_versions (model_id, version, status, framework,
                    input_description, code_config_sha256, weight_sha256)
                VALUES (%s, 'v1', 'BUILDING', 'PyTorch', 'RGB', %s, %s)
            """, (model_id, "a" * 64, "b" * 64))
    data = client.get("/api/models/list").json()["data"]
    assert data["total"] == 2
    assert any(item["id"] == model_id and item["production_version_id"] == version_id for item in data["items"])
