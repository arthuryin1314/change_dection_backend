"""Isolated real-auth server for manual model-worker acceptance (never production)."""
from argparse import ArgumentParser
import asyncio
from contextlib import asynccontextmanager
import json
import math
import os
from pathlib import Path
import secrets
import shutil
import subprocess
import sys
from tempfile import TemporaryDirectory
from uuid import uuid4

from dotenv import load_dotenv
import psycopg2
from psycopg2 import sql
from sqlalchemy.engine import make_url
import uvicorn

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))


async def serve(directory, port, images, scratch, ticket75_fixtures):
    from main import app
    from config.db_config import AsyncSessionLocal, async_engine
    from models.users import User
    from models.images import Image
    from services.image.storage import IMAGE_DIR
    import rasterio
    from rasterio.warp import transform_bounds
    from utils.security.passwords import get_password_hash

    original = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with original(application):
            async with AsyncSessionLocal() as db:
                users = []
                for username, phone, admin in (("ticket58-admin", "13900000058", True),
                                                ("ticket58-reader", "13900000059", False)):
                    user = User(username=username, phone=phone, password=get_password_hash("Ticket58Pass1"), is_admin=admin)
                    db.add(user)
                    users.append(user)
                await db.flush()
                records = []
                for index, source_path in enumerate(images):
                    with rasterio.open(source_path) as source:
                        if source.driver != "GTiff" or source.count != 3 or any(dtype != "uint8" for dtype in source.dtypes):
                            raise ValueError(f"验收影像需要三波段 uint8 GeoTIFF：{source_path.name}")
                        if source.crs is None:
                            raise ValueError(f"验收影像缺少 CRS：{source_path.name}")
                        bbox = list(transform_bounds(source.crs, "EPSG:4326", *source.bounds))
                    if not all(math.isfinite(value) for value in bbox) or bbox[0] >= bbox[2] or bbox[1] >= bbox[3]:
                        raise ValueError(f"验收影像无法转换到有效的经纬度范围：{source_path.name}")
                    for user in users:
                        destination = scratch / IMAGE_DIR / str(user.id) / f"{index}-{source_path.name}"
                        destination.parent.mkdir(parents=True, exist_ok=True)
                        shutil.copyfile(source_path, destination)
                        image = Image(user_id=user.id, image_name=source_path.stem,
                                      image_type="RGB", img_path=str(destination), bbox=bbox)
                        db.add(image)
                        await db.flush()
                        records.append({"image_id": image.id, "user_phone": user.phone,
                                        "name": image.image_name, "bbox": bbox})
                await db.commit()
                state_file = directory / "state.json"
                state = json.loads(state_file.read_text(encoding="utf-8"))
                state["images"] = records
                if ticket75_fixtures is not None:
                    from tests.acceptance.ticket75_acceptance import seed_saved_results
                    owner = users[0]
                    owned = [record for record in records if record["user_phone"] == owner.phone]
                    state["ticket75"] = await seed_saved_results(db, owner.id, owned, ticket75_fixtures)
                state_file.write_text(json.dumps(state, ensure_ascii=False), encoding="utf-8")
                if records:
                    print(f"已为两个验收角色登记 {len(images)} 幅影像；仅使用本次临时副本，未发布 GeoServer 图层。", flush=True)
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


def check_worker_cleanup(state):
    # Old #58/#59 state files do not contain these paths. Their original check
    # remains usable; newly started environments also inspect their own workers.
    directories = [Path(value) for value in state.get("worker_directories", [])]
    for directory in directories:
        if directory.exists() and any(directory.iterdir()):
            raise RuntimeError(f"本次 Worker 工作目录仍有残留：{directory}")
    if not directories:
        return
    containers = subprocess.run([
        "docker", "ps", "-aq", "--filter", "label=rs.model-inference=true",
    ], capture_output=True, text=True, check=True, timeout=30).stdout.split()
    containers += subprocess.run([
        "docker", "ps", "-aq", "--filter", "label=rs.model-validation=true",
    ], capture_output=True, text=True, check=True, timeout=30).stdout.split()
    if containers:
        details = subprocess.run(["docker", "inspect", *containers], capture_output=True,
                                 text=True, check=True, timeout=30)
        for container in json.loads(details.stdout):
            for mount in container["Mounts"]:
                mounted = mount["Source"].replace("\\", "/").casefold().rstrip("/")
                for directory in directories:
                    native = directory.as_posix().casefold()
                    # Docker Desktop can expose E:/... as /run/desktop/mnt/host/e/...
                    desktop = "/run/desktop/mnt/host/" + native[0] + native[2:] if directory.drive else native
                    if mounted.startswith(native + "/") or mounted.startswith(desktop + "/"):
                        raise RuntimeError(f"本次 Worker 容器尚未清理：{container['Name']}")


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=ROOT / ".tmp" / "ticket58-live")
    parser.add_argument("--port", type=int, default=8158)
    parser.add_argument("--image", type=Path, action="append", default=[],
                        help="登记到两个隔离角色的三波段 uint8 GeoTIFF，可重复指定；不发布 GeoServer")
    parser.add_argument("--ticket75-fixtures", type=Path, help="登记 #75 样例目录中的影像和已保存成果")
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
            check_worker_cleanup(state)
            if "worker_directories" in state:
                print("隔离数据库、临时资产和Worker凭据已清理；本次 Worker 容器和工作目录检查通过。")
            else:
                print("隔离数据库、临时资产和Worker凭据已清理；旧验收环境仍需按原文档检查容器和工作目录。")
            return
        directory.mkdir(parents=True, exist_ok=True)
        images = [path.resolve(strict=True) for path in args.image]
        if args.ticket75_fixtures is not None:
            from tests.acceptance.ticket75_acceptance import IMAGE_NAMES
            args.ticket75_fixtures = args.ticket75_fixtures.resolve(strict=True)
            images.extend((args.ticket75_fixtures / f"{name}.tif").resolve(strict=True) for name in IMAGE_NAMES)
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
                (directory / "state.json").write_text(json.dumps({
                    "database": database, "scratch": scratch,
                    "worker_directories": [str(directory / name) for name in ("jobs", "build-jobs", "inference-jobs")],
                }), encoding="utf-8")
                env_file = directory / "worker.env"
                shared = ("DATABASE_URL", "MODEL_ASSET_DIR", "CLASSIFICATION_RESULT_DIR",
                          "CHANGE_INPUT_SNAPSHOT_DIR", "CHANGE_RESULT_ARTIFACT_DIR")
                env_file.write_text("\n".join(f"{key}={json.dumps(os.environ[key])}" for key in shared) + "\n", encoding="utf-8")
                env_file.chmod(0o600)
                print(f"隔离验收后端：http://127.0.0.1:{args.port}；Worker环境文件：{env_file}", flush=True)
                os.chdir(scratch)
                try:
                    asyncio.run(serve(directory, args.port, images, Path(scratch), args.ticket75_fixtures))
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
