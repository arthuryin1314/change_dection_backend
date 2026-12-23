"""Serve the A1 business timing fixture in a fresh, verified PostgreSQL database."""

from argparse import ArgumentParser
import asyncio
from contextlib import asynccontextmanager, closing, suppress
import json
import os
from pathlib import Path
from secrets import token_hex
import socket
from tempfile import TemporaryDirectory
from uuid import uuid4

from dotenv import dotenv_values
import psycopg2
from psycopg2 import sql
import uvicorn

from tests.benchmark.server.events import ServerEvents
from tests.support.postgres import DATABASE_PREFIX, postgres_url, require_isolated_postgres, verify_postgres_connection


ROOT = Path(__file__).resolve().parents[3]


def _connect(url):
    # A connection error is safe to report without repeating a DSN or password.
    try:
        return psycopg2.connect(url.set(drivername='postgresql').render_as_string(hide_password=False), connect_timeout=5)
    except psycopg2.Error as error:
        raise RuntimeError('无法连接 A1 所配置的 PostgreSQL 服务') from error


def _write_json(file, data):
    temporary = file.with_suffix('.writing')
    temporary.write_text(json.dumps(data, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')
    temporary.replace(file)


def _configure_database(admin, configured, run_id):
    name = DATABASE_PREFIX + run_id
    with admin.cursor() as cursor:
        cursor.execute(sql.SQL('CREATE DATABASE {} TEMPLATE template0').format(sql.Identifier(name)))
    return configured.set(database=name)


def _verify_and_enable_postgis(target, run_id):
    dsn = target.render_as_string(hide_password=False)
    os.environ.update(DATABASE_URL=dsn, POSTGRES_INTEGRATION_DATABASE_URL=dsn, POSTGRES_INTEGRATION_RUN_ID=run_id)
    with closing(_connect(target)) as db:
        db.autocommit = True
        verify_postgres_connection(db, target.database)
        with db.cursor() as cursor:
            cursor.execute(sql.SQL('COMMENT ON DATABASE {} IS %s').format(sql.Identifier(target.database)), (run_id,))
            verify_postgres_connection(db, target.database, run_id=run_id)
            cursor.execute('CREATE EXTENSION postgis')
    require_isolated_postgres(os.environ)


async def _serve(directory, scratch, listener, events, count):
    from config.db_config import AsyncSessionLocal, async_engine
    from inference_worker.worker import InferenceWorker
    from main import app
    from services.model.storage import get_model_asset_store
    from tests.benchmark.server.fixtures import SyntheticContainer, prepare_history, seed_accounts
    from tests.benchmark.server.stages import observe_service_stages

    original = app.router.lifespan_context
    store = get_model_asset_store()
    worker = InferenceWorker(AsyncSessionLocal, store, SyntheticContainer(), scratch / 'jobs', scratch / 'classifications')
    api_origin = f'http://127.0.0.1:{listener.getsockname()[1]}'

    async def work():
        while True:
            if not await worker.run_once():
                await asyncio.sleep(0.05)

    @asynccontextmanager
    async def lifespan(application):
        async with original(application):
            accounts = await seed_accounts(AsyncSessionLocal, store, count, scratch)
            task = asyncio.create_task(work())
            try:
                await prepare_history(AsyncSessionLocal, accounts[1])
                _write_json(directory / 'fixture.json', {
                    'runId': events.run_id, 'apiOrigin': api_origin, 'accounts': accounts,
                    'inferenceBoundary': 'synthetic-container',
                })
                print(f'A1 隔离后端已准备 {len(accounts)} 个账号：{api_origin}', flush=True)
                yield
            finally:
                task.cancel()
                with suppress(asyncio.CancelledError):
                    await task

    app.router.lifespan_context = lifespan
    server = uvicorn.Server(uvicorn.Config(events.wrap(app), log_level='warning', access_log=False,
                                           lifespan='on', timeout_graceful_shutdown=10))

    async def stop_when_requested():
        while not (directory / 'stop').exists():
            await asyncio.sleep(0.2)
        server.should_exit = True

    stop = asyncio.create_task(stop_when_requested())
    try:
        with observe_service_stages(events, worker):
            await server.serve(sockets=[listener])
        if not server.started:
            raise RuntimeError('A1 隔离后端未完成启动')
    finally:
        stop.cancel()
        with suppress(asyncio.CancelledError):
            await stop
        await async_engine.dispose()


def _serve_run(directory, args, admin, configured):
    directory.mkdir(parents=True, exist_ok=False)
    run_id = uuid4().hex
    with socket.socket() as listener:
        listener.bind(('127.0.0.1', args.port))
        target = _configure_database(admin, configured, run_id)
        try:
            with TemporaryDirectory(prefix='assets-', dir=directory) as temporary:
                scratch = Path(temporary)
                _write_json(directory / 'state.json', {'runId': run_id, 'database': target.database,
                                                      'scratch': scratch.name, 'pid': os.getpid()})
                _verify_and_enable_postgis(target, run_id)
                os.environ.update(PYTHON_DOTENV_DISABLED='1', SQL_ECHO='false', JWT_SECRET_KEY=token_hex(32),
                                  JWT_ALGORITHM='HS256', JWT_ACCESS_TOKEN_EXPIRE_HOURS='1',
                                  SMS_VERIFICATION_HMAC_KEY='',
                                  GEOSERVER_URL='http://127.0.0.1:0/geoserver', GEOSERVER_USER='a1-unused',
                                  GEOSERVER_PASSWORD='a1-unused', GEOSERVER_WORKSPACE='a1-unused')
                for variable, subdirectory in (
                    ('CHANGE_RESULT_ARTIFACT_DIR', 'artifacts'), ('CHANGE_INPUT_SNAPSHOT_DIR', 'snapshots'),
                    ('CLASSIFICATION_RESULT_DIR', 'classifications'), ('MODEL_ASSET_DIR', 'models'),
                ):
                    os.environ[variable] = str(scratch / subdirectory)
                with (directory / 'server.jsonl').open('x', encoding='utf-8', newline='\n') as stream:
                    os.chdir(scratch)
                    try:
                        asyncio.run(_serve(directory, scratch, listener, ServerEvents(run_id, stream), args.accounts))
                    finally:
                        os.chdir(ROOT)
                        (directory / 'fixture.json').unlink(missing_ok=True)
        finally:
            # Only the database reserved by CREATE above belongs to this invocation.
            with admin.cursor() as cursor:
                cursor.execute(sql.SQL('DROP DATABASE {} WITH (FORCE)').format(sql.Identifier(target.database)))
    print('A1 隔离后端已停止，验收数据库、临时影像及凭据已清理。', flush=True)


def _check_cleanup(directory, admin):
    state = json.loads((directory / 'state.json').read_text(encoding='utf-8'))
    with admin.cursor() as cursor:
        cursor.execute('SELECT 1 FROM pg_catalog.pg_database WHERE datname = %s', (state['database'],))
        database_exists = cursor.fetchone() is not None
    if database_exists or (directory / state['scratch']).exists() or (directory / 'fixture.json').exists():
        raise RuntimeError('A1 隔离数据库、临时影像或凭据尚未清理')
    print('A1 清理核验通过。已保留本轮 server.jsonl。', flush=True)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument('command', choices=('serve', 'stop', 'check'))
    parser.add_argument('--directory', type=Path, required=True)
    parser.add_argument('--port', type=int, default=8258)
    parser.add_argument('--accounts', type=int, default=158)
    args = parser.parse_args()
    directory = args.directory.resolve()
    scratch_root = (ROOT / '.tmp').resolve()
    if scratch_root not in directory.parents:
        parser.error('--directory 必须位于后端仓库 .tmp 下')
    if not 2 <= args.accounts <= 158:
        parser.error('--accounts 必须在 2 到 158 之间')
    if not 0 <= args.port <= 65535:
        parser.error('--port 必须在 0 到 65535 之间')
    if args.command == 'stop':
        if not (directory / 'state.json').is_file():
            parser.error('找不到本轮 A1 state.json')
        (directory / 'stop').touch()
        return
    environment = {**dotenv_values(ROOT / '.env', interpolate=False), **os.environ}
    configured = postgres_url(environment.get('DATABASE_URL') or '', environment)
    if configured.port is None:
        configured = configured.set(port=5432)
    with closing(_connect(configured.set(database='postgres'))) as admin:
        admin.autocommit = True
        verify_postgres_connection(admin, 'postgres')
        if args.command == 'check':
            _check_cleanup(directory, admin)
        else:
            _serve_run(directory, args, admin, configured)


if __name__ == '__main__':
    main()
