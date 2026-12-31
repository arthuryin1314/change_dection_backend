import asyncio
import hashlib
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from uuid import uuid4

import psycopg2
import pytest
from psycopg2 import sql

from config.db_config import AsyncSessionLocal, async_engine
from crud.change import results as change_result_crud
from services.change import orchestration as change_orchestration
from services.change.results import get_request_response
from services.change.submissions import claim_submission
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


@pytest.fixture(autouse=True)
def _isolate_async_connection_pool(monkeypatch, tmp_path):
    # A disposable database restarts IDs at 1, so its files need isolation too.
    monkeypatch.setenv("CHANGE_RESULT_ARTIFACT_DIR", str(tmp_path / "artifacts"))
    monkeypatch.setenv("CHANGE_INPUT_SNAPSHOT_DIR", str(tmp_path / "snapshots"))
    asyncio.run(async_engine.dispose(close=False))
    yield
    asyncio.run(async_engine.dispose(close=False))


def _database_url() -> str:
    return os.environ["DATABASE_URL"].replace(
        "postgresql+asyncpg://",
        "postgresql://",
        1,
    )


def _seed():
    suffix = uuid4().hex
    connection = psycopg2.connect(_database_url())
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                "INSERT INTO user_info (username, phone, password) VALUES (%s, %s, %s) RETURNING id",
                (f"change-{suffix}", f"8{suffix[:10]}", "not-a-login-secret"),
            )
            user_id = cursor.fetchone()[0]
            image_ids = []
            for period in ("before", "after"):
                cursor.execute(
                    "INSERT INTO images (user_id, image_name, img_path) VALUES (%s, %s, %s) RETURNING id",
                    (user_id, period, f"{period}.tif"),
                )
                image_ids.append(cursor.fetchone()[0])
        connection.commit()
        return {"user_id": user_id,
                "before_image_id": image_ids[0], "after_image_id": image_ids[1]}
    finally:
        connection.close()


def _cleanup(user_id: int) -> None:
    connection = psycopg2.connect(_database_url())
    try:
        with connection.cursor() as cursor:
            cursor.execute("DELETE FROM user_info WHERE id = %s", (user_id,))
        connection.commit()
    finally:
        connection.close()


def test_matrix_migration_distinguishes_legacy_format_and_protects_partial_history():
    schema = sql.Identifier(f"change_mapping_{uuid4().hex}")
    migration = Path("migrations/044_comparison_matrix_before_mapping.sql")
    upgrade = migration.read_text(encoding="utf-8")
    rollback = (migration.parent / "rollback" / migration.name).read_text(encoding="utf-8")
    connection = psycopg2.connect(_database_url())
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
            cursor.execute(sql.SQL("SET search_path TO {}").format(schema))
            cursor.execute("""
                CREATE TABLE change_results (
                    id serial PRIMARY KEY, user_id bigint, status text, calculation_version text,
                    grid_policy_version text, artifact_metadata json, calculated_at timestamptz,
                    completed_at timestamptz, matrix_m2 json
                );
                INSERT INTO change_results (status, calculation_version, grid_policy_version, matrix_m2)
                VALUES ('SUCCEEDED', 'transition-matrix-v1', 'same-grid-v0', '[[1]]'),
                       ('SUCCEEDED', 'other', 'same-grid-v0', '[[2]]');
            """)
            cursor.execute(upgrade)
            cursor.execute(upgrade)
            cursor.execute("SELECT mapping_status FROM change_results ORDER BY id")
            assert cursor.fetchall() == [("LEGACY_NO_MAP",), (None,)]
            cursor.execute(rollback)
            cursor.execute(upgrade)
            cursor.execute("UPDATE change_results SET status = 'FAILED', mapping_status = 'FAILED' WHERE id = 2")
            with pytest.raises(psycopg2.errors.RaiseException, match="无法回退"):
                cursor.execute(rollback)
            cursor.execute("ROLLBACK")
            cursor.execute("SELECT mapping_status, matrix_m2 FROM change_results WHERE id = 2")
            assert cursor.fetchone() == ("FAILED", [[2]])
    finally:
        with connection.cursor() as cursor:
            cursor.execute("ROLLBACK")
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(schema))
        connection.close()


def test_mapping_recovery_migration_preserves_saved_history_and_blocks_unsafe_rollback():
    schema = sql.Identifier(f"change_mapping_recovery_{uuid4().hex}")
    migration = Path("migrations/045_comparison_mapping_recovery.sql")
    upgrade = migration.read_text(encoding="utf-8")
    rollback = (migration.parent / "rollback" / migration.name).read_text(encoding="utf-8")
    connection = psycopg2.connect(_database_url())
    connection.autocommit = True
    try:
        with connection.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE SCHEMA {}").format(schema))
            cursor.execute(sql.SQL("SET search_path TO {}").format(schema))
            cursor.execute("""
                CREATE TABLE user_info (id bigint PRIMARY KEY);
                INSERT INTO user_info VALUES (1);
                CREATE TABLE change_results (
                    id bigint PRIMARY KEY, user_id bigint, status text, mapping_status varchar(20),
                    calculated_at timestamptz, completed_at timestamptz, matrix_m2 json
                );
                INSERT INTO change_results (id, user_id, status, mapping_status, matrix_m2)
                VALUES (1, 1, 'SUCCEEDED', 'LEGACY_NO_MAP', '[[1]]'),
                       (2, 1, 'PROCESSING', 'RUNNING', '[[2]]');
            """)
            cursor.execute(upgrade)
            cursor.execute(upgrade)
            cursor.execute(rollback)
            cursor.execute(upgrade)
            cursor.execute("SELECT mapping_status, matrix_m2 FROM change_results ORDER BY id")
            assert cursor.fetchall() == [("LEGACY_NO_MAP", [[1]]), ("RUNNING", [[2]])]

            cursor.execute("UPDATE change_results SET mapping_status='STOPPING' WHERE id=2")
            with pytest.raises(psycopg2.errors.RaiseException, match="无法回退迁移 045"):
                cursor.execute(rollback)
            cursor.execute("ROLLBACK")
            cursor.execute("SELECT mapping_status, matrix_m2 FROM change_results WHERE id=2")
            assert cursor.fetchone() == ("STOPPING", [[2]])

            operation = str(uuid4())
            cursor.execute("UPDATE change_results SET mapping_status='STOPPED' WHERE id=2")
            cursor.execute("INSERT INTO change_mapping_requests (user_id, request_id, result_id) VALUES (1, %s, 2)", (operation,))
            cursor.execute("DELETE FROM change_results WHERE id=2")
            cursor.execute("SELECT result_id FROM change_mapping_requests WHERE request_id=%s", (operation,))
            assert cursor.fetchone() == (None,)
            with pytest.raises(psycopg2.errors.RaiseException, match="无法回退迁移 045"):
                cursor.execute(rollback)
            cursor.execute("ROLLBACK")
    finally:
        with connection.cursor() as cursor:
            cursor.execute("ROLLBACK")
            cursor.execute(sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(schema))
        connection.close()


def test_migrations_004_and_005_backfill_legacy_rows_and_are_idempotent():
    schema_name = f"change_migration_{uuid4().hex}"
    connection = psycopg2.connect(_database_url())
    try:
        with connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("CREATE SCHEMA {}").format(sql.Identifier(schema_name))
            )
            cursor.execute(
                sql.SQL("SET search_path TO {}").format(sql.Identifier(schema_name))
            )
            cursor.execute("CREATE TABLE user_info (id BIGINT PRIMARY KEY)")
            cursor.execute("CREATE TABLE images (id INTEGER PRIMARY KEY)")
            cursor.execute("CREATE TABLE model_library (id INTEGER PRIMARY KEY)")
            cursor.execute("CREATE TABLE classification_results (id VARCHAR(32) PRIMARY KEY)")
            cursor.execute(Path("migrations/003_change_results.sql").read_text(encoding="utf-8"))
            cursor.execute("INSERT INTO user_info (id) VALUES (1)")
            cursor.execute("INSERT INTO images (id) VALUES (1), (2)")
            cursor.execute("INSERT INTO model_library (id) VALUES (1)")
            cursor.execute(
                "INSERT INTO classification_results (id) VALUES ('before'), ('after')"
            )
            cursor.execute(
                """
                INSERT INTO change_results (
                    request_id, user_id, before_image_id, after_image_id,
                    source_model_id, before_result_id, after_result_id,
                    before_identity_sha256, after_identity_sha256,
                    status, lease_owner, started_at, heartbeat_at
                )
                VALUES (
                    %s, 1, 1, 2, 1, 'before', 'after', %s, %s,
                    'SUCCEEDED', 'legacy-worker', NOW(), NOW()
                )
                """,
                (str(uuid4()), "a" * 64, "b" * 64),
            )

            migration = Path("migrations/004_change_result_analysis.sql").read_text(
                encoding="utf-8"
            )
            cursor.execute(migration)
            cursor.execute(migration)
            orchestration_migration = Path(
                "migrations/005_change_orchestration.sql"
            ).read_text(encoding="utf-8")
            cursor.execute(orchestration_migration)
            cursor.execute(orchestration_migration)
            cursor.execute(
                """
                SELECT calculation_version, grid_policy_version,
                       analysis_identity_sha256, analysis_metadata
                FROM change_results
                """
            )
            assert cursor.fetchone() == (
                "transition-matrix-v1",
                "same-grid-v0",
                None,
                None,
            )
            cursor.execute(
                """
                SELECT column_name, is_nullable
                FROM information_schema.columns
                WHERE table_schema = %s
                  AND table_name = 'change_results'
                  AND column_name IN ('calculation_version', 'grid_policy_version')
                """,
                (schema_name,),
            )
            assert dict(cursor.fetchall()) == {
                "calculation_version": "NO",
                "grid_policy_version": "NO",
            }
            cursor.execute(
                """
                SELECT phase, submitted_inputs->>'before_image_id',
                       submitted_inputs->>'after_image_id'
                FROM change_results
                """
            )
            assert cursor.fetchone() == ("SUCCEEDED", "1", "2")
            cursor.execute("SELECT request_fingerprint FROM change_requests")
            legacy_fingerprint, = cursor.fetchone()
            assert legacy_fingerprint.startswith("legacy:")

            cursor.execute(Path("migrations/020_change_request_period_progress.sql").read_text(encoding="utf-8"))
            deletion_migration = Path("migrations/021_change_request_deletion.sql").read_text(encoding="utf-8")
            cursor.execute(deletion_migration)
            cursor.execute("SELECT request_fingerprint, change_result_id, unaccepted_inputs_sha256 FROM change_requests")
            assert cursor.fetchone() == (legacy_fingerprint, 1, None)

            cursor.execute("""
                UPDATE change_results SET status = 'FAILED', phase = 'MERGED', error_data = '{"merged_into": 42}'
            """)
            cursor.execute(deletion_migration)
            cursor.execute(orchestration_migration)
            cursor.execute("SELECT request_fingerprint, change_result_id, unaccepted_inputs_sha256 FROM change_requests")
            assert cursor.fetchall() == [("deleted", None, None)]
            cursor.execute("DELETE FROM change_results")
            cursor.execute("SELECT count(*) FROM change_requests")
            assert cursor.fetchone()[0] == 1
            cursor.execute("DELETE FROM user_info WHERE id = 1")
            cursor.execute("SELECT count(*) FROM change_requests")
            assert cursor.fetchone()[0] == 0
    finally:
        connection.rollback()
        with connection.cursor() as cursor:
            cursor.execute("SET search_path TO public")
            cursor.execute(
                sql.SQL("DROP SCHEMA IF EXISTS {} CASCADE").format(
                    sql.Identifier(schema_name)
                )
            )
        connection.commit()
        connection.close()


def test_postgres_full_identity_collision_rebinds_requests_to_one_winner():
    seeded = _seed()
    request_ids = (str(uuid4()), str(uuid4()))
    owners = (uuid4().hex, uuid4().hex)
    submitted = {
        "before_image_id": seeded["before_image_id"],
        "after_image_id": seeded["after_image_id"],
        "model_id": 11,
    }

    async def scenario():
        claims = []
        for index in range(2):
            async with AsyncSessionLocal() as db:
                claim = await claim_submission(
                    db,
                    request_id=request_ids[index],
                    request_fingerprint=hashlib.sha256(
                        request_ids[index].encode()
                    ).hexdigest(),
                    preparation_key=hashlib.sha256(
                        f"prep-{request_ids[index]}".encode()
                    ).hexdigest(),
                    submitted_inputs=submitted,
                    user_id=seeded["user_id"],
                    owner=owners[index],
                    now=datetime.now(timezone.utc),
                )
                await db.commit()
                claims.append(claim)

        barrier = asyncio.Barrier(2)

        async def freeze(index):
            await barrier.wait()
            async with AsyncSessionLocal() as db:
                return await change_orchestration.set_frozen_identity(
                    db,
                    result_id=claims[index].row.id,
                    user_id=seeded["user_id"],
                    owner=owners[index],
                    orchestration_identity_sha256="f" * 64,
                    before_identity_sha256="b" * 64,
                    after_identity_sha256="a" * 64,
                    frozen_inputs={"test": index},
                    now=datetime.now(timezone.utc),
                )

        return claims, await asyncio.gather(freeze(0), freeze(1))

    try:
        claims, winners = asyncio.run(scenario())
        assert winners[0].id == winners[1].id

        connection = psycopg2.connect(_database_url())
        try:
            with connection.cursor() as cursor:
                cursor.execute(
                    """
                    SELECT status, phase, count(*)
                    FROM change_results
                    WHERE id IN (%s, %s)
                    GROUP BY status, phase
                    ORDER BY status, phase
                    """,
                    (claims[0].row.id, claims[1].row.id),
                )
                assert cursor.fetchall() == [
                    ("FAILED", "MERGED", 1),
                    ("PROCESSING", "WAITING_BEFORE", 1),
                ]
                cursor.execute(
                    """
                    SELECT count(DISTINCT change_result_id), count(*)
                    FROM change_requests
                    WHERE user_id = %s AND request_id IN (%s, %s)
                    """,
                    (seeded["user_id"], request_ids[0], request_ids[1]),
                )
                assert cursor.fetchone() == (1, 2)
        finally:
            connection.close()
    finally:
        _cleanup(seeded["user_id"])


def test_postgres_old_progress_query_never_publishes_failure():
    seeded = _seed()
    request_id = str(uuid4())
    now = datetime.now(timezone.utc)

    async def scenario():
        async with AsyncSessionLocal() as db:
            await claim_submission(
                db,
                request_id=request_id,
                request_fingerprint="f" * 64,
                preparation_key="p" * 64,
                submitted_inputs={
                    "before_image_id": seeded["before_image_id"],
                    "after_image_id": seeded["after_image_id"],
                    "model_id": 11,
                },
                user_id=seeded["user_id"],
                owner=uuid4().hex,
                now=now - timedelta(minutes=3),
            )
            await db.commit()
        async with AsyncSessionLocal() as db:
            response = await get_request_response(db, request_id, seeded["user_id"])
        async with AsyncSessionLocal() as db:
            stored = await change_result_crud.get_by_request(db, request_id, seeded["user_id"])
            assert stored.status == "PROCESSING"
            assert stored.heartbeat_at == now - timedelta(minutes=3)
        return response

    try:
        status, _, data = asyncio.run(scenario())

        assert status == 202
        assert data["checking"] is True
        assert data["phase"] == "PREPARING"
        assert data["completed_at"] is None
    finally:
        _cleanup(seeded["user_id"])


def test_postgres_stale_scan_preserves_requests_with_a_persisted_heartbeat(monkeypatch):
    seeded = _seed()
    user_id = seeded["user_id"]
    stale_id, active_id = str(uuid4()), str(uuid4())
    submitted = {
        "before_image_id": seeded["before_image_id"],
        "after_image_id": seeded["after_image_id"],
        "model_id": 11,
    }
    monkeypatch.setattr(change_orchestration, "STALE_SCAN_INTERVAL_SECONDS", 0.01)

    async def scenario():
        now = datetime.now(timezone.utc)
        active_owner = uuid4().hex
        async with AsyncSessionLocal() as db:
            for request_id, owner in ((stale_id, uuid4().hex), (active_id, active_owner)):
                claim = await claim_submission(
                    db,
                    request_id=request_id,
                    request_fingerprint=hashlib.sha256(request_id.encode()).hexdigest(),
                    preparation_key=hashlib.sha256(f"prep-{request_id}".encode()).hexdigest(),
                    submitted_inputs=submitted,
                    user_id=user_id,
                    owner=owner,
                    now=now - timedelta(minutes=3),
                )
                assert claim.should_start
            active_result_id = claim.row.id
            await db.commit()

        async with AsyncSessionLocal() as db:
            assert await change_orchestration.set_phase(
                db,
                result_id=active_result_id,
                user_id=user_id,
                owner=active_owner,
                phase="ENSURING_BEFORE",
                now=now,
            )
        async with AsyncSessionLocal() as db:
            active = await change_result_crud.get_by_request(db, active_id, user_id)
            assert active.phase == "ENSURING_BEFORE"
            assert active.heartbeat_at == now

        change_orchestration.start_stale_scan()
        try:
            async with asyncio.timeout(5):
                while True:
                    async with AsyncSessionLocal() as db:
                        stale = await change_result_crud.get_by_request(db, stale_id, user_id)
                        if stale.status == "FAILED":
                            active = await change_result_crud.get_by_request(db, active_id, user_id)
                            break
                    await asyncio.sleep(0.01)

            assert stale.phase == "FAILED"
            assert stale.error_code == "INPUT_VERSION_UNAVAILABLE"
            assert stale.error_http_status == 409
            assert stale.error_data["retryable"] is False
            assert active.status == "PROCESSING"
            assert active.phase == "ENSURING_BEFORE"
            assert active.heartbeat_at == now
        finally:
            await change_orchestration.stop_change_orchestration()

    try:
        asyncio.run(scenario())
    finally:
        _cleanup(user_id)
