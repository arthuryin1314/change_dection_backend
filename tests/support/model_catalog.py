"""Shared PostgreSQL catalog and model-package upload fixtures."""

import os
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from fastapi import FastAPI
from fastapi.testclient import TestClient
import psycopg2
from psycopg2 import sql
import pytest
from sqlalchemy import create_engine
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool

from tests.support.model_package_fixtures import package_bytes


CATALOG_MIGRATION = Path("migrations/010_system_model_catalog.sql")


@pytest.fixture
def catalog(isolated_postgres):
    from config.db_config import get_db
    from router.model import routes as model_routes
    from utils.security.get_user_by_token import get_current_user

    schema = "catalog_55_" + uuid4().hex
    connection = psycopg2.connect(os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1))
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema)))
            cursor.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(schema)))
            cursor.execute("""
                CREATE TABLE user_info (id BIGINT PRIMARY KEY);
                INSERT INTO user_info VALUES (1), (2);
                CREATE TABLE model_library (id INTEGER PRIMARY KEY, model_name TEXT);
                INSERT INTO model_library VALUES (10, '旧模型');
                CREATE TABLE classification_results (
                    id TEXT PRIMARY KEY,
                    source_model_id INTEGER REFERENCES model_library(id) ON DELETE SET NULL,
                    source_snapshot JSON, classes_path TEXT
                );
                CREATE TABLE change_results (
                    id INTEGER PRIMARY KEY,
                    source_model_id INTEGER REFERENCES model_library(id) ON DELETE SET NULL,
                    before_snapshot JSON, after_snapshot JSON
                );
                INSERT INTO classification_results VALUES
                    ('history', 10, '{"model":{"id":10,"name":"历史模型名称"}}', 'retained.tif');
                INSERT INTO change_results VALUES
                    (1, 10, '{"identity_sha256":"before"}', '{"identity_sha256":"after"}');
            """)
            cursor.execute(CATALOG_MIGRATION.read_text(encoding="utf-8"))
            cursor.execute(Path("migrations/011_model_package_assets.sql").read_text(encoding="utf-8"))
            cursor.execute(Path("migrations/012_model_build_attempts.sql").read_text(encoding="utf-8"))
            cursor.execute(Path("migrations/024_model_version_offline_audit.sql").read_text(encoding="utf-8"))
            cursor.execute(Path("migrations/025_operation_notifications.sql").read_text(encoding="utf-8"))
            cursor.execute(Path("migrations/036_model_validation_progress.sql").read_text(encoding="utf-8"))
            cursor.execute(Path("migrations/035_model_upload_submissions.sql").read_text(encoding="utf-8"))
        engine = create_async_engine(
            os.environ["DATABASE_URL"], poolclass=NullPool,
            connect_args={"server_settings": {"search_path": schema}},
        )
        sessions = async_sessionmaker(engine, expire_on_commit=False)
        app = FastAPI()
        app.include_router(model_routes.router)

        async def database():
            async with sessions() as session:
                yield session

        app.dependency_overrides[get_db] = database
        user = SimpleNamespace(id=1, is_admin=False)
        app.dependency_overrides[get_current_user] = lambda: user
        with TestClient(app) as client:
            yield connection, client, user
    finally:
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(sql.Identifier(schema)))
        connection.close()


@pytest.fixture(params=["migration", "orm"])
def uploads(catalog, tmp_path, request):
    from services.model.storage import LocalModelAssetStore, get_model_asset_store

    connection, client, user = catalog
    if request.param == "orm":
        from models.Base import Base
        from models.system_models import ModelBuildAttempt, ModelUploadSubmission, ModelValidationOperation, SystemModel, SystemModelVersion
        with connection.cursor() as cursor:
            cursor.execute("SELECT current_schema()")
            schema = cursor.fetchone()[0]
            cursor.execute("DROP TABLE model_upload_submissions, model_validation_operations, model_build_attempts, system_models, system_model_versions CASCADE")
        engine = create_engine(os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql+psycopg2://", 1), connect_args={"options": f"-csearch_path={schema}"})
        try:
            Base.metadata.create_all(engine, tables=[
                SystemModel.__table__, SystemModelVersion.__table__, ModelBuildAttempt.__table__,
                ModelValidationOperation.__table__,
                ModelUploadSubmission.__table__,
            ])
        finally:
            engine.dispose()
    with connection.cursor() as cursor:
        # The catalog migration fixture has only the fields needed by its legacy
        # migration checks. Give DELETE access to the current reference tables.
        cursor.execute("ALTER TABLE user_info ADD COLUMN username VARCHAR(50), ADD COLUMN phone VARCHAR(20)")
        cursor.execute("ALTER TABLE classification_results ADD COLUMN user_id BIGINT, ADD COLUMN status VARCHAR(16), "
                       "ADD COLUMN identity_sha256 VARCHAR(64)")
        cursor.execute("ALTER TABLE change_results ADD COLUMN user_id BIGINT, ADD COLUMN status VARCHAR(16), "
                       "ADD COLUMN submitted_inputs JSON, ADD COLUMN mapping_status VARCHAR(20)")
        cursor.execute(Path("migrations/013_inference_jobs.sql").read_text(encoding="utf-8"))
        cursor.execute(Path("migrations/014_binary_change_tasks.sql").read_text(encoding="utf-8"))
        cursor.execute(Path("migrations/019_inference_job_execution_stage.sql").read_text(encoding="utf-8"))
        cursor.execute(Path("migrations/023_classification_result_jobs.sql").read_text(encoding="utf-8"))
        cursor.execute(Path("migrations/026_inference_recovery.sql").read_text(encoding="utf-8"))
        cursor.execute(Path("migrations/028_inference_progress_updated_at.sql").read_text(encoding="utf-8"))
        cursor.execute(Path("migrations/039_binary_change_requests.sql").read_text(encoding="utf-8"))
        # The catalog fixture needs the Worker columns in 046, but has no business attempts.
        cursor.execute("CREATE TABLE personal_tasks (id SERIAL PRIMARY KEY, kind VARCHAR(32))")
        cursor.execute("CREATE TABLE personal_task_attempts (status VARCHAR(16))")
        cursor.execute(Path("migrations/046_running_task_stops.sql").read_text(encoding="utf-8"))
        cursor.execute(Path("migrations/047_binary_result_repairs.sql").read_text(encoding="utf-8"))
        cursor.execute("UPDATE user_info SET is_admin = true WHERE id = %s", (user.id,))
    user.is_admin = True
    store = LocalModelAssetStore(tmp_path / "private")
    client.app.dependency_overrides[get_model_asset_store] = lambda: store
    return connection, client, user, store


def upload(client, manifest=None, **fields):
    return client.post("/api/models/upload", data=fields, files={"file": ("model.zip", package_bytes(manifest), "application/zip")})
