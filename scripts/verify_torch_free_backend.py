"""Run backend checks, with a disposable PostgreSQL database when needed.

Run from the backend repository in its Torch-free environment after installing
requirements-dev.txt. DATABASE_URL (or .env) must identify a PostgreSQL account
allowed to create databases and enable PostGIS. The configured database is not
modified; only a uniquely named acceptance database is created and dropped.
"""

import asyncio
from argparse import ArgumentParser
from contextlib import contextmanager
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from dotenv import load_dotenv
import psycopg2
from psycopg2 import sql


ROOT = Path(__file__).resolve().parents[1]
SCRATCH_ROOT = ROOT / ".tmp"


@contextmanager
def phase(status, name):
    try:
        yield
    except BaseException:
        status[name] = "失败"
        raise
    else:
        status[name] = "通过"


def run_pytest(arguments: list[str], status, *, scratch: Path) -> int:
    command = [
        sys.executable, "-m", "pytest", *(arguments or ["tests", "-q"]), "-ra", "-p", "no:cacheprovider",
        "--tb=short", "--basetemp=" + str(scratch / "pytest"),
    ]
    with phase(status, "pytest"):
        code = subprocess.run(command, cwd=ROOT, env=os.environ).returncode
    if code != 0:
        status["pytest"] = f"失败（退出码 {code}）"
    return code


def run_isolated(level: str, arguments: list[str], status) -> int:
    sys.path.insert(0, str(ROOT))
    from tests.support.postgres import DATABASE_PREFIX, postgres_url, verify_postgres_connection

    with phase(status, "验收环境"):
        for package in ("torch", "torchvision"):
            if importlib.util.find_spec(package) is not None:
                raise RuntimeError(f"验收环境不能安装 {package}")
        load_dotenv(ROOT / ".env")
        if not os.environ.get("DATABASE_URL"):
            raise RuntimeError("隔离建库需要配置 DATABASE_URL")
        configured = postgres_url(os.environ["DATABASE_URL"], os.environ)
        if configured.port is None:
            configured = configured.set(port=5432)
        admin_url = configured.set(drivername="postgresql", database="postgres")

    database_name = DATABASE_PREFIX + uuid4().hex
    run_id = uuid4().hex
    with phase(status, "隔离库准备"):
        admin = psycopg2.connect(admin_url.render_as_string(hide_password=False), connect_timeout=5)
    admin.autocommit = True
    try:
        with phase(status, "隔离库准备"):
            verify_postgres_connection(admin, "postgres")
            with admin.cursor() as cursor:
                cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database_name)))
        print(f"已创建隔离验收库：{database_name}", flush=True)
        try:
            target = configured.set(database=database_name)
            target_dsn = target.render_as_string(hide_password=False)
            os.environ["DATABASE_URL"] = target_dsn
            os.environ["POSTGRES_INTEGRATION_DATABASE_URL"] = target_dsn
            os.environ["POSTGRES_INTEGRATION_RUN_ID"] = run_id
            os.environ["RUN_POSTGRES_INTEGRATION"] = "1"
            with phase(status, "隔离库准备"):
                database = psycopg2.connect(
                    target.set(drivername="postgresql").render_as_string(hide_password=False), connect_timeout=5,
                )
            try:
                database.autocommit = True
                with phase(status, "隔离库准备"):
                    verify_postgres_connection(database, database_name)
                    with database.cursor() as cursor:
                        cursor.execute(
                            sql.SQL("COMMENT ON DATABASE {} IS %s").format(sql.Identifier(database_name)), (run_id,),
                        )
                    verify_postgres_connection(database, database_name, run_id=run_id)
                    with database.cursor() as cursor:
                        cursor.execute("CREATE EXTENSION IF NOT EXISTS postgis")
                # Startup cleanup jobs must also see isolated upload directories.
                with TemporaryDirectory(prefix="check-", dir=SCRATCH_ROOT) as scratch:
                    for variable, directory in (
                        ("CLASSIFICATION_RESULT_DIR", "classifications"),
                        ("CHANGE_INPUT_SNAPSHOT_DIR", "snapshots"),
                        ("CHANGE_RESULT_ARTIFACT_DIR", "artifacts"),
                        ("VECTOR_EXPORT_DIR", "vector-exports"),
                        ("PDF_EXPORT_DIR", "pdf-exports"),
                        ("CHANGE_ZIP_EXPORT_DIR", "change-zip-exports"),
                    ):
                        os.environ[variable] = str(Path(scratch) / directory)
                    with phase(status, "无 Torch Web 启停"):
                        os.chdir(scratch)
                        try:
                            from fastapi.testclient import TestClient
                            from main import app
                            from config.db_config import async_engine

                            with TestClient(app) as client:
                                response = client.get("/openapi.json")
                                response.raise_for_status()
                            asyncio.run(async_engine.dispose(close=False))
                        finally:
                            os.chdir(ROOT)
                    if level == "startup":
                        return 0
                    with phase(status, "迁移"):
                        verify_postgres_connection(database, database_name, run_id=run_id)
                        with database.cursor() as cursor:
                            for migration in sorted((ROOT / "migrations").glob("*.sql")):
                                cursor.execute(migration.read_text(encoding="utf-8"))
                    return run_pytest(arguments, status, scratch=Path(scratch))
            finally:
                database.close()
        finally:
            with phase(status, "隔离库清理"):
                with admin.cursor() as cursor:
                    cursor.execute(
                        sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database_name))
                    )
            print(f"已删除隔离验收库：{database_name}", flush=True)
    finally:
        admin.close()


def main() -> int:
    parser = ArgumentParser(description=__doc__, allow_abbrev=False)
    parser.add_argument("--level", choices=("daily", "http", "postgres", "startup", "all"), default="all")
    selection, arguments = parser.parse_known_args()
    level = selection.level
    if level == "startup" and arguments:
        parser.error("startup 不接收 pytest 参数")
    os.environ["PYTHONIOENCODING"] = "utf-8"
    os.environ["PYTHONUTF8"] = "1"
    os.environ.setdefault("RUN_CONTAINER_INTEGRATION", "0")
    isolated = level in {"postgres", "startup", "all"}
    status = {
        "验收环境": "未执行（当前级别不需要隔离建库）" if not isolated else "未执行（尚未检查）",
        "隔离库准备": "未执行（当前级别无需数据库）" if not isolated else "未执行（隔离准备未开始）",
        "无 Torch Web 启停": "未执行（当前级别不运行实际启停）" if not isolated else "未执行（前置步骤未通过）",
        "迁移": "未执行（当前级别无需迁移）" if level in {"daily", "http", "startup"} else "未执行（前置步骤未通过）",
        "pytest": "未执行（当前级别仅验收启动）" if level == "startup" else "未执行（前置步骤未通过）",
        "隔离库清理": "未执行（没有创建隔离库）",
    }
    try:
        SCRATCH_ROOT.mkdir(exist_ok=True)
        if level in {"http", "postgres"}:
            arguments = [*(arguments or ["-q"]), "-m", level]
        if isolated:
            return run_isolated(level, arguments, status)
        os.environ["RUN_POSTGRES_INTEGRATION"] = "0"
        with TemporaryDirectory(prefix="check-", dir=SCRATCH_ROOT) as scratch:
            return run_pytest(arguments, status, scratch=Path(scratch))
    except RuntimeError as error:
        print(f"后端验证失败：{error}", file=sys.stderr)
        return 1
    finally:
        for step, outcome in status.items():
            print(f"{step}：{outcome}", flush=True)


if __name__ == "__main__":
    raise SystemExit(main())
