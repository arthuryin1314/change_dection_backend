from contextlib import closing
import os
from pathlib import Path
from uuid import uuid4

import psycopg2
from psycopg2 import sql
import pytest

from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS
MIGRATIONS = Path(__file__).resolve().parents[2] / "migrations"
DETECTION_RETIREMENT = MIGRATIONS / "030_retire_legacy_detection_tables.sql"


@pytest.fixture
def retirement_schema():
    target = f"retire_legacy_{uuid4().hex}"
    neighbor = f"neighbor_{uuid4().hex}"
    dsn = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
    with closing(psycopg2.connect(dsn)) as connection, connection.cursor() as cursor:
        connection.autocommit = True
        cursor.execute(sql.SQL("CREATE SCHEMA {}; CREATE SCHEMA {}").format(
            sql.Identifier(target), sql.Identifier(neighbor),
        ))
        cursor.execute(sql.SQL("SET search_path TO {}, {}, public").format(
            sql.Identifier(target), sql.Identifier(neighbor),
        ))
        try:
            yield cursor, target, neighbor
        finally:
            cursor.execute("ROLLBACK")
            cursor.execute(sql.SQL("DROP SCHEMA {}, {} CASCADE").format(
                sql.Identifier(target), sql.Identifier(neighbor),
            ))


@pytest.fixture
def legacy_detection(retirement_schema):
    cursor, _, _ = retirement_schema
    cursor.execute("""
        CREATE TABLE user_info (id INTEGER PRIMARY KEY);
        INSERT INTO user_info VALUES (17);
        CREATE TABLE detection_tasks (
            id SERIAL PRIMARY KEY, user_id INTEGER REFERENCES user_info(id)
        );
        CREATE TABLE analysis_results (
            id SERIAL PRIMARY KEY, task_id INTEGER REFERENCES detection_tasks(id)
        );
        CREATE INDEX ix_detection_tasks_user ON detection_tasks (user_id);
        CREATE INDEX ix_analysis_results_task ON analysis_results (task_id);
    """)
    return retirement_schema


def test_empty_detection_tables_and_owned_objects_are_retired(legacy_detection):
    cursor, target, neighbor = legacy_detection
    cursor.execute(sql.SQL("""
        CREATE TABLE {neighbor}.detection_tasks (id INTEGER PRIMARY KEY);
        CREATE TABLE {neighbor}.analysis_results (id INTEGER PRIMARY KEY);
        INSERT INTO {neighbor}.detection_tasks VALUES (23);
        INSERT INTO {neighbor}.analysis_results VALUES (29);
    """).format(neighbor=sql.Identifier(neighbor)))

    migration = DETECTION_RETIREMENT.read_text(encoding="utf-8")
    cursor.execute(migration)
    cursor.execute(migration)

    cursor.execute("""
        SELECT relname FROM pg_class
        WHERE relnamespace = %s::regnamespace AND relname IN (
            'detection_tasks', 'analysis_results', 'ix_detection_tasks_user',
            'ix_analysis_results_task', 'detection_tasks_id_seq', 'analysis_results_id_seq'
        )
    """, (target,))
    assert cursor.fetchall() == []
    cursor.execute(sql.SQL("""
        SELECT user_info.id, tasks.id, results.id FROM user_info
        CROSS JOIN {neighbor}.detection_tasks AS tasks
        CROSS JOIN {neighbor}.analysis_results AS results
    """).format(neighbor=sql.Identifier(neighbor)))
    assert cursor.fetchall() == [(17, 23, 29)]


@pytest.mark.parametrize("table", ["detection_tasks", "analysis_results"])
def test_detection_retirement_preserves_both_tables_when_either_has_data(legacy_detection, table):
    cursor, _, _ = legacy_detection
    relation = sql.Identifier(table)
    cursor.execute(sql.SQL("INSERT INTO {} (id) VALUES (42)").format(relation))

    with pytest.raises(psycopg2.errors.RaiseException, match=table):
        cursor.execute(DETECTION_RETIREMENT.read_text(encoding="utf-8"))
    cursor.execute("ROLLBACK")

    cursor.execute("SELECT to_regclass('analysis_results'), to_regclass('detection_tasks')")
    assert cursor.fetchone() == ("analysis_results", "detection_tasks")
    cursor.execute(sql.SQL("SELECT id FROM {}").format(relation))
    assert cursor.fetchall() == [(42,)]


def test_detection_retirement_rolls_back_when_the_task_table_has_external_dependencies(legacy_detection):
    cursor, _, _ = legacy_detection
    cursor.execute("CREATE VIEW custom_detection_view AS SELECT id FROM detection_tasks")

    with pytest.raises(psycopg2.errors.DependentObjectsStillExist, match="custom_detection_view"):
        cursor.execute(DETECTION_RETIREMENT.read_text(encoding="utf-8"))
    cursor.execute("ROLLBACK")

    cursor.execute("SELECT id FROM custom_detection_view")
    assert cursor.fetchall() == []
    cursor.execute("INSERT INTO detection_tasks (user_id) VALUES (17) RETURNING id")
    task_id = cursor.fetchone()[0]
    cursor.execute("INSERT INTO analysis_results (task_id) VALUES (%s) RETURNING task_id", (task_id,))
    assert cursor.fetchone() == (task_id,)
