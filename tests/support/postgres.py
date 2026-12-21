"""Shared PostgreSQL isolation checks for backend acceptance tests."""

from collections.abc import Mapping
from contextlib import closing
import os
import re

import psycopg2
from psycopg2.extensions import connection
import pytest
from sqlalchemy.engine import URL, make_url
from sqlalchemy.exc import ArgumentError
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import NullPool


DATABASE_PREFIX = "torch_free_check_"
POSTGRES_MARKS = [pytest.mark.postgres, pytest.mark.usefixtures("isolated_postgres")]
REQUIRES_CONTAINER_INTEGRATION = pytest.mark.skipif(
    os.environ.get("RUN_POSTGRES_INTEGRATION") != "1" or os.environ.get("RUN_CONTAINER_INTEGRATION") != "1",
    reason="需要显式启用隔离 PostgreSQL 与真实 GPU 容器验收",
)
CONTAINER_MARKS = [*POSTGRES_MARKS, REQUIRES_CONTAINER_INTEGRATION]


def schema_sessions(database: connection):
    with database.cursor() as cursor:
        cursor.execute("SELECT current_schema()")
        schema = cursor.fetchone()[0]
    engine = create_async_engine(
        os.environ["DATABASE_URL"], poolclass=NullPool, connect_args={"server_settings": {"search_path": schema}},
    )
    return engine, async_sessionmaker(engine, expire_on_commit=False)


def postgres_url(value: str, environment: Mapping[str, str]) -> URL:
    try:
        url = make_url(value)
    except (ArgumentError, ValueError):
        raise RuntimeError("PostgreSQL 验证需要有效的 DATABASE_URL") from None
    if url.drivername != "postgresql+asyncpg" or not url.database or not url.host or not url.username:
        raise RuntimeError("PostgreSQL 验证需要带主机、用户、库名的 postgresql+asyncpg URL")
    if url.query or "," in url.host or environment.get("PGHOSTADDR") or environment.get("PGSERVICE"):
        raise RuntimeError("PostgreSQL 验证需要单一显式目标，拒绝 URL 查询参数、PGHOSTADDR 和 PGSERVICE")
    return url


def verify_postgres_connection(
    database: connection, expected_name: str, *, run_id: str | None = None,
) -> None:
    with database.cursor() as cursor:
        cursor.execute(
            "SELECT current_database(), pg_catalog.shobj_description(oid, 'pg_database') "
            "FROM pg_catalog.pg_database WHERE datname = current_database()"
        )
        identity = cursor.fetchone()
    if identity is None or identity[0] != expected_name or (run_id is not None and identity[1] != run_id):
        raise RuntimeError("PostgreSQL 实际连接目标与本轮隔离配置不符，或缺少隔离建库标记")


def require_isolated_postgres(environment: Mapping[str, str]) -> URL:
    expected = environment.get("POSTGRES_INTEGRATION_DATABASE_URL")
    current = environment.get("DATABASE_URL")
    if not expected or not current:
        raise RuntimeError("PostgreSQL 集成需要显式设置 POSTGRES_INTEGRATION_DATABASE_URL 和 DATABASE_URL")
    if current != expected:
        raise RuntimeError("DATABASE_URL 与 POSTGRES_INTEGRATION_DATABASE_URL 的目标不一致")
    target = postgres_url(current, environment)
    name = target.database
    if name is None or target.port is None or not re.fullmatch(rf"{DATABASE_PREFIX}[0-9a-f]{{32}}", name):
        raise RuntimeError("PostgreSQL 目标缺少显式端口，或不是本轮隔离验收库")
    run_id = environment.get("POSTGRES_INTEGRATION_RUN_ID")
    if not run_id or not re.fullmatch(r"[0-9a-f]{32}", run_id):
        raise RuntimeError("PostgreSQL 集成需要显式设置本轮 POSTGRES_INTEGRATION_RUN_ID")
    try:
        dsn = target.set(drivername="postgresql").render_as_string(hide_password=False)
        with closing(psycopg2.connect(dsn, connect_timeout=5)) as database:
            verify_postgres_connection(database, name, run_id=run_id)
    except psycopg2.Error:
        raise RuntimeError("无法只读核实 PostgreSQL 隔离验收库，请检查配置及连通性") from None
    return target
