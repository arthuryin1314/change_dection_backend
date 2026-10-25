"""Isolated real-auth server for manual model-worker acceptance (never production)."""
from argparse import ArgumentParser
import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
import secrets
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from dotenv import load_dotenv
import psycopg2
from psycopg2 import sql
from sqlalchemy.engine import make_url
import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


async def serve(directory, port):
    from main import app
    from config.db_config import AsyncSessionLocal, async_engine
    from models.users import User
    from utils.security import get_password_hash

    original = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with original(application):
            async with AsyncSessionLocal() as db:
                for username, phone, admin in (("ticket58-admin", "13900000058", True),
                                                ("ticket58-reader", "13900000059", False)):
                    db.add(User(username=username, phone=phone, password=get_password_hash("Ticket58Pass1"), is_admin=admin))
                await db.commit()
            yield

    app.router.lifespan_context = lifespan
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning"))

    async def stop():
        while not (directory / "stop").exists():
            await asyncio.sleep(0.5)
        server.should_exit = True

    monitor = asyncio.create_task(stop())
    try:
        await server.serve()
    finally:
        monitor.cancel()
        await async_engine.dispose()


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=ROOT / ".tmp" / "ticket58-live")
    parser.add_argument("--port", type=int, default=8158)
    parser.add_argument("command", choices=["serve", "stop", "check"])
    args = parser.parse_args()
    directory = args.directory.resolve()
    load_dotenv(ROOT / ".env")
    configured = make_url(os.environ["DATABASE_URL"])
    admin = psycopg2.connect(configured.set(drivername="postgresql", database="postgres").render_as_string(hide_password=False))
    admin.autocommit = True
    try:
        if args.command == "stop":
            (directory / "stop").touch()
            return
        if args.command == "check":
            state = json.loads((directory / "state.json").read_text(encoding="utf-8"))
            with admin.cursor() as cursor:
                cursor.execute("SELECT datname FROM pg_database WHERE datname=%s", (state["database"],))
                if cursor.fetchone() is not None or Path(state["scratch"]).exists() or (directory / "worker.env").exists():
                    raise RuntimeError("验收数据库、临时资产或Worker凭据尚未清理")
            print("隔离数据库、临时资产和Worker凭据已清理；另执行文档中的Docker容器检查。")
            return
        directory.mkdir(parents=True, exist_ok=True)
        if (directory / "worker.env").exists():
            raise RuntimeError("此目录已有验收环境；请先结束并检查原环境")
        (directory / "stop").unlink(missing_ok=True)
        database = "ticket58_live_" + uuid4().hex
        with admin.cursor() as cursor:
            cursor.execute(sql.SQL("CREATE DATABASE {}").format(sql.Identifier(database)))
        try:
            target = configured.set(database=database)
            os.environ["DATABASE_URL"] = target.render_as_string(hide_password=False)
            os.environ["JWT_SECRET_KEY"] = secrets.token_hex(32)
            os.environ["SQL_ECHO"] = "false"
            with psycopg2.connect(target.set(drivername="postgresql").render_as_string(hide_password=False)) as db:
                with db.cursor() as cursor:
                    cursor.execute("CREATE EXTENSION IF NOT EXISTS postgis")
            with TemporaryDirectory(prefix="ticket58-live-") as scratch:
                for variable, name in (("CLASSIFICATION_RESULT_DIR", "classifications"), ("CHANGE_INPUT_SNAPSHOT_DIR", "snapshots"),
                                       ("CHANGE_RESULT_ARTIFACT_DIR", "artifacts"), ("MODEL_ASSET_DIR", "models")):
                    os.environ[variable] = str(Path(scratch) / name)
                (directory / "state.json").write_text(json.dumps({"database": database, "scratch": scratch}), encoding="utf-8")
                env_file = directory / "worker.env"
                env_file.write_text("\n".join(f"{key}={json.dumps(os.environ[key])}" for key in ("DATABASE_URL", "MODEL_ASSET_DIR")) + "\n", encoding="utf-8")
                env_file.chmod(0o600)
                print(f"隔离验收后端：http://127.0.0.1:{args.port}；Worker环境文件：{env_file}", flush=True)
                os.chdir(scratch)
                try:
                    asyncio.run(serve(directory, args.port))
                finally:
                    os.chdir(ROOT)
                    env_file.unlink(missing_ok=True)
        finally:
            with admin.cursor() as cursor:
                cursor.execute(sql.SQL("DROP DATABASE {} WITH (FORCE)").format(sql.Identifier(database)))
    finally:
        admin.close()


if __name__ == "__main__":
    main()
