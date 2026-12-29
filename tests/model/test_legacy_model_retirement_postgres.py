from contextlib import closing
import os
from pathlib import Path
from uuid import uuid4

import psycopg2
from psycopg2 import sql
import pytest
from sqlalchemy import create_engine

from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS
MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
RETIREMENT = MIGRATIONS / "029_retire_legacy_model_uploads.sql"


@pytest.fixture
def retirement_schema():
    name = f"retire_model_{uuid4().hex}"
    dsn = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
    with closing(psycopg2.connect(dsn)) as connection, connection.cursor() as cursor:
        connection.autocommit = True
        cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(name)))
        cursor.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(name)))
        try:
            yield cursor, name
        finally:
            cursor.execute("ROLLBACK")
            cursor.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(sql.Identifier(name)))


@pytest.fixture
def legacy_schema(retirement_schema):
    cursor, _ = retirement_schema
    cursor.execute("""
        CREATE TABLE model_info (id SERIAL PRIMARY KEY);
        CREATE TABLE model_library (id SERIAL PRIMARY KEY);
        CREATE INDEX ix_model_library_id ON model_library (id);
        CREATE TABLE classification_results (id TEXT PRIMARY KEY DEFAULT 'historical', source_model_id INTEGER);
        CREATE TABLE change_results (id BIGSERIAL PRIMARY KEY, source_model_id INTEGER);
        CREATE TABLE detection_tasks (id SERIAL PRIMARY KEY, model_id INTEGER);
    """)
    return cursor


@pytest.mark.parametrize(("table", "field"), [
    ("model_info", "id"),
    ("model_library", "id"),
    ("classification_results", "source_model_id"),
    ("change_results", "source_model_id"),
    ("detection_tasks", "model_id"),
])
def test_retirement_refuses_any_remaining_legacy_model_data(legacy_schema, table, field):
    cursor = legacy_schema
    # Legacy databases can contain a live reference even without a foreign key.
    relation = sql.Identifier(table)
    column = sql.Identifier(field)
    cursor.execute(sql.SQL("INSERT INTO {} ({}) VALUES (42)").format(relation, column))

    with pytest.raises(psycopg2.errors.RaiseException, match=table):
        cursor.execute(RETIREMENT.read_text(encoding="utf-8"))
    cursor.execute("ROLLBACK")
    cursor.execute(sql.SQL("SELECT {} FROM {}").format(column, relation))
    assert cursor.fetchone() == (42,)
    cursor.execute("SELECT to_regclass('model_info'), to_regclass('model_library'), to_regclass('ix_model_library_id')")
    assert cursor.fetchone() == ("model_info", "model_library", "ix_model_library_id")


def test_retirement_removes_only_legacy_structure_and_keeps_history_and_zip_catalog(retirement_schema, legacy_schema):
    cursor, schema = retirement_schema
    cursor.execute("""
        CREATE TABLE user_info (id SERIAL PRIMARY KEY);
        INSERT INTO user_info DEFAULT VALUES;
        ALTER TABLE classification_results
            ADD FOREIGN KEY (source_model_id) REFERENCES model_library(id),
            ADD COLUMN source_snapshot JSON,
            ADD COLUMN classes_path TEXT;
        ALTER TABLE change_results
            ADD FOREIGN KEY (source_model_id) REFERENCES model_library(id),
            ADD COLUMN submitted_inputs JSON,
            ADD COLUMN before_snapshot JSON,
            ADD COLUMN after_snapshot JSON;
        ALTER TABLE detection_tasks
            ADD FOREIGN KEY (model_id) REFERENCES model_info(id),
            ADD COLUMN user_id INTEGER REFERENCES user_info(id),
            ADD COLUMN result_path TEXT;
        CREATE INDEX ix_old_detection_model ON detection_tasks (model_id);
        CREATE INDEX ix_detection_tasks_user ON detection_tasks (user_id);
        INSERT INTO classification_results (source_snapshot, classes_path)
            VALUES ('{"model":{"id":42,"name":"历史名称"}}', 'classifications/retained.tif');
        INSERT INTO change_results (submitted_inputs, before_snapshot, after_snapshot)
            VALUES ('{"model_id":42}', '{"source":{"model":{"name":"历史名称"}}}', '{"classes_path":"after.tif"}');
        INSERT INTO detection_tasks (user_id, result_path) VALUES (1, 'results/retained.tif');
    """)
    for name in ("010_system_model_catalog.sql", "011_model_package_assets.sql"):
        cursor.execute((MIGRATIONS / name).read_text(encoding="utf-8"))
    cursor.execute("""
        INSERT INTO system_models (model_name, model_type) VALUES ('已验证 ZIP 模型', 'land-cover');
        INSERT INTO system_model_versions (model_id, version, status, framework, input_description,
            code_config_sha256, weight_sha256, image_digest, package_sha256, storage_key)
        VALUES (1, 'v1', 'AVAILABLE', 'PyTorch', 'RGB', repeat('a', 64), repeat('b', 64), 'sha256:image',
            repeat('c', 64), 'fixture-package');
        UPDATE system_models SET production_version_id = 1;
    """)
    neighbor = sql.Identifier(f"neighbor_{uuid4().hex}")
    cursor.execute(sql.SQL("CREATE SCHEMA {}").format(neighbor))
    try:
        cursor.execute(sql.SQL("CREATE TABLE {}.model_library (id INTEGER PRIMARY KEY)").format(neighbor))
        cursor.execute(sql.SQL("INSERT INTO {}.model_library VALUES (42)").format(neighbor))
        cursor.execute(sql.SQL("SET search_path TO {}, {}, public").format(sql.Identifier(schema), neighbor))
        for _ in range(2):
            cursor.execute(RETIREMENT.read_text(encoding="utf-8"))

        cursor.execute(sql.SQL("SELECT id FROM {}.model_library").format(neighbor))
        assert cursor.fetchone() == (42,)
    finally:
        cursor.execute("ROLLBACK")
        cursor.execute(sql.SQL("DROP SCHEMA {} CASCADE").format(neighbor))

    cursor.execute("""
        SELECT to_regclass('model_library'), to_regclass('model_info'), to_regclass('model_library_id_seq'),
               to_regclass('model_info_id_seq'), to_regclass('ix_model_library_id'), to_regclass('ix_old_detection_model')
    """)
    assert cursor.fetchone() == (None,) * 6
    cursor.execute("""
        SELECT count(*) FROM pg_attribute
        WHERE (attrelid, attname) IN (('classification_results'::regclass, 'source_model_id'),
                                    ('change_results'::regclass, 'source_model_id'),
                                    ('detection_tasks'::regclass, 'model_id')) AND NOT attisdropped
    """)
    assert cursor.fetchone() == (0,)
    cursor.execute("SELECT source_snapshot, classes_path FROM classification_results")
    assert cursor.fetchone() == ({"model": {"id": 42, "name": "历史名称"}}, "classifications/retained.tif")
    cursor.execute("SELECT submitted_inputs, before_snapshot, after_snapshot FROM change_results")
    assert cursor.fetchone() == (
        {"model_id": 42}, {"source": {"model": {"name": "历史名称"}}}, {"classes_path": "after.tif"},
    )
    cursor.execute("SELECT id, user_id, result_path, to_regclass('ix_detection_tasks_user') FROM detection_tasks")
    assert cursor.fetchone() == (1, 1, "results/retained.tif", "ix_detection_tasks_user")
    cursor.execute("""
        SELECT model.model_name, version.version, version.storage_key, version.package_sha256
        FROM system_models AS model JOIN system_model_versions AS version ON model.production_version_id = version.id
    """)
    assert cursor.fetchone() == ("已验证 ZIP 模型", "v1", "fixture-package", "c" * 64)


def test_retirement_rolls_back_when_another_object_depends_on_the_legacy_schema(legacy_schema):
    cursor = legacy_schema
    cursor.execute("CREATE VIEW custom_model_view AS SELECT id FROM model_library")
    with pytest.raises(psycopg2.errors.DependentObjectsStillExist, match="custom_model_view"):
        cursor.execute(RETIREMENT.read_text(encoding="utf-8"))
    cursor.execute("ROLLBACK")
    cursor.execute("SELECT model_id FROM detection_tasks")
    assert cursor.fetchall() == []
    cursor.execute("SELECT id FROM custom_model_view")
    assert cursor.fetchall() == []


def test_fresh_orm_and_replayed_migrations_keep_legacy_model_storage_absent(retirement_schema):
    from main import app  # noqa: F401 - imports the application's model metadata
    from models.Base import Base

    cursor, schema = retirement_schema
    cursor.execute(sql.SQL("SET search_path TO {}, public").format(sql.Identifier(schema)))
    engine = create_engine(
        os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql+psycopg2://", 1),
        connect_args={"options": f"-csearch_path={schema},public"},
    )
    try:
        Base.metadata.create_all(engine, checkfirst=False)
    finally:
        engine.dispose()

    def assert_legacy_schema_absent():
        cursor.execute("""
            SELECT table_name FROM information_schema.tables
            WHERE table_schema = current_schema() AND table_name IN ('model_info', 'model_library')
        """)
        assert cursor.fetchall() == []
        cursor.execute("""
            SELECT table_name FROM information_schema.columns WHERE table_schema = current_schema()
              AND (table_name, column_name) IN (('classification_results', 'source_model_id'),
                                                ('change_results', 'source_model_id'),
                                                ('detection_tasks', 'model_id'))
        """)
        assert cursor.fetchall() == []

    assert_legacy_schema_absent()
    migrations = sorted(MIGRATIONS.glob("*.sql"))
    for _ in range(2):
        for migration in migrations:
            cursor.execute(migration.read_text(encoding="utf-8"))
        assert_legacy_schema_absent()
