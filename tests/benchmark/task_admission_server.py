"""Serve disposable G2 submission fixtures from the current checkout."""

from argparse import ArgumentParser
import asyncio
from collections import defaultdict
from contextlib import ExitStack, closing, contextmanager
from functools import wraps
from hashlib import file_digest
from inspect import iscoroutinefunction
import json
import os
from pathlib import Path
import re
import shutil
from tempfile import TemporaryDirectory
from time import perf_counter
from unittest.mock import patch

from dotenv import dotenv_values
from sqlalchemy import event, select

from tests.benchmark.server import __main__ as server, fixtures
from tests.benchmark.server.events import request_context
from tests.support.postgres import DATABASE_PREFIX, postgres_url, require_isolated_postgres, verify_postgres_connection


RUNTIME_PROFILES = server.ROOT / 'model_worker/runtime-profiles.inference.json'
RELEASES = server.ROOT / 'evidence/spec-17/model-archive/releases.json'
MODELS = (
    ('deeplab_xception', 'DeepLabV3+ Xception', 'land-cover'),
    ('lcd_net', 'LCD-Net', 'change-detection'),
)
QUEUE_ONLY = 'formal-model-queue-only'
DOCKER_GPU = 'real-docker-gpu'

LEDGER_QUERIES = {
    'receipts': """
        SELECT user_id, request_id::text, result_id, task_id FROM identification_requests
        UNION ALL
        SELECT user_id, request_id::text, result_id, personal_task_id FROM binary_change_requests
        UNION ALL
        SELECT user_id, request_id, change_result_id::text, NULL FROM change_requests
        ORDER BY user_id
    """,
    'comparisons': """
        SELECT user_id, id, status, phase, submitted_inputs->'model'->>'version' AS version,
            submitted_inputs->'before'->>'result_id' AS b, submitted_inputs->'after'->>'result_id' AS a
        FROM change_results ORDER BY user_id
    """,
    'tasks': """
        SELECT user_id, kind, id, current_attempt_no, attempt_no, business_id, operation_id,
            status, started_at, finished_at, failure
        FROM personal_tasks JOIN personal_task_attempts ON task_id = id ORDER BY user_id, attempt_no
    """,
    'jobs': """
        SELECT coalesce(c.user_id, b.user_id) AS user_id, j.id,
            coalesce(j.result_id, j.binary_result_id) AS result_id, j.version_id, j.status,
            j.created_at, j.started_at, j.finished_at, j.failure->>'code' AS failure,
            coalesce(c.source_image_id, (b.inputs->0->>'id')::int) AS image_id,
            coalesce(c.image_content_sha256, b.inputs->0->>'sha256') AS digest,
            coalesce(c.source_snapshot->>'image_content_version', b.inputs->0->>'content_version') AS content_version,
            coalesce(c.inference_parameters->>'mask_sha256', b.inputs->0->>'mask_sha256') AS mask,
            b.inputs->1->>'id' AS after_id, b.inputs->1->>'sha256' AS after_digest,
            b.inputs->1->>'content_version' AS after_version, b.inputs->1->>'mask_sha256' AS after_mask
        FROM inference_jobs j
        LEFT JOIN classification_results c ON c.id = j.result_id
        LEFT JOIN binary_change_results b ON b.id = j.binary_result_id
        ORDER BY user_id, j.created_at
    """,
    'notices': """
        SELECT initiator_id, operation_id, o.outcome, recipient_id, n.target_id, n.outcome AS notice
        FROM notification_operations o LEFT JOIN operation_notifications n USING (operation_id, operation_type)
        ORDER BY initiator_id
    """,
}


def account_kinds(count):
    if count == 3:
        return ['identification', 'classification', 'binary']
    if count == 158:
        return ['identification'] * 64 + ['classification'] * 47 + ['binary'] * 47
    raise ValueError('G2 验收账号数须为 3 或 158')


async def seed_models(db, store, catalog):
    from model_worker.config import WorkerConfig
    from models.system_models import SystemModel, SystemModelVersion
    from services.model.packages import parse_model_package

    releases = {entry['model']: entry for entry in json.loads(RELEASES.read_text(encoding='utf-8-sig')) if entry['current']}
    runtime = WorkerConfig.read(RUNTIME_PROFILES)
    for key, title, kind in MODELS:
        release = releases[key]
        archive = server.ROOT.parent / '模型库' / release['archive']
        with archive.open('rb') as stream:
            if file_digest(stream, 'sha256').hexdigest() != release['sha256']:
                raise ValueError(f'正式模型包 {archive.name} 的 SHA256 与归档记录不符')
            stream.seek(0)
            package = parse_model_package(stream)
        with package:
            manifest = package.manifest
            if (manifest.model_type, manifest.version, package.package_sha256, package.dependency_sha256) != (
                kind, release['version'], release['package_sha256'], release['dependency_sha256'],
            ):
                raise ValueError(f'正式模型包 {archive.name} 的版本或依赖与归档记录不符')
            profiles = [profile for profile in runtime.matching_profiles(manifest, package.dependency_sha256, None)
                        if profile.id == release['inference_profile'] and profile.image_digest is not None]
            if len(profiles) != 1:
                raise ValueError(f'正式模型包 {archive.name} 缺少唯一批准的推理镜像')
            model = SystemModel(model_type=kind, model_name=title)
            db.add(model)
            await db.flush()
            version = SystemModelVersion(
                model_id=model.id, version=manifest.version, status='AVAILABLE',
                framework=f'{manifest.framework.name} {manifest.framework.version}',
                input_description='G2 正式模型验收', input_bands=manifest.input_bands,
                resource_requirements=manifest.resources.model_dump(), code_config_sha256=package.code_config_sha256,
                weight_sha256=package.weight_sha256, package_sha256=package.package_sha256,
                dependency_sha256=package.dependency_sha256, manifest_sha256=package.manifest_sha256,
                manifest=manifest.model_dump(mode='json', exclude_none=True), image_digest=profiles[0].image_digest,
                storage_key=store.put(package.assets),
                asset_index=[dict(path=a.path, sha256=a.sha256, size=a.size, kind=a.kind) for a in package.assets],
            )
            db.add(version)
            await db.flush()
            model.production_version_id = version.id
            catalog[kind] = dict(modelId=model.id, modelLabel=title, version=version.version,
                                 versionId=version.id, package=version.package_sha256)
    return catalog['land-cover']['modelId']


async def seed_accounts(sessions, store, count, scratch, whole_images):
    import rasterio
    from rasterio.warp import transform_bounds

    from models.images import Image
    from services.image.content import capture_content
    from services.image.source_files import external_mask_path, optional_mask_identity
    from utils.content_hash import ContentChangedError, FileIdentity, resolve_stable_content_sha256

    expected_db = require_isolated_postgres(os.environ)
    async with sessions() as db:
        if db.bind.url != expected_db:
            raise RuntimeError('G2 影像和模型只能初始化到本轮隔离库')

    catalog = {}

    async def register(db, asset_store):
        return await seed_models(db, asset_store, catalog)

    if whole_images is not None:
        copies = []
        for period, source in zip(('before', 'after'), whole_images, strict=True):
            destination = scratch / f'{period}.tif'
            shutil.copyfile(source, destination)
            for suffix in ('.ovr', '.msk'):
                sidecar = source.with_suffix(source.suffix + suffix)
                if sidecar.is_file():
                    shutil.copyfile(sidecar, destination.with_suffix(destination.suffix + suffix))
            copies.append(destination)
        whole_images = tuple(copies)

    accounts = await fixtures.seed_accounts(sessions, store, count, scratch, whole_images, seed_model=register)
    images_by_id = {}
    for account, kind in zip(accounts, account_kinds(count), strict=True):
        account['kind'] = kind
        account.update(catalog['change-detection' if kind == 'binary' else 'land-cover'])
        for period in ('before', 'after'):
            images_by_id[account[f'{period}ImageId']] = account, period

    async with sessions() as db:
        rows = (await db.scalars(select(Image).where(Image.id.in_(images_by_id)).order_by(Image.id))).all()
        if whole_images is not None:
            for image in rows:
                _, period = images_by_id[image.id]
                source = whole_images[0 if period == 'before' else 1]
                mask = source.with_suffix('.tif.msk')
                if mask.is_file():
                    Path(image.img_path).with_suffix('.tif.msk').hardlink_to(mask)
        verified = {}
        for image in rows:
            account, period = images_by_id[image.id]
            path = Path(image.img_path)
            if whole_images is None:
                with rasterio.open(path, 'r+') as raster:
                    raster.crs = 'EPSG:32651'
                    raster.transform = rasterio.transform.from_origin(340000, 3550000, 0.8, 0.8)
                    image.bbox = list(transform_bounds(raster.crs, 'EPSG:4326', *raster.bounds))
                    red = raster.read(1)
                    red[5, 5] = image.id % 253 + 1
                    raster.write(red, 1)
            identity = FileIdentity.from_path(path)
            mask_identity = optional_mask_identity(external_mask_path(path), follow_symlinks=False)
            identity_pair = (identity, mask_identity)
            if identity_pair not in verified:
                sha256, read_identity = resolve_stable_content_sha256(path)
                if identity != read_identity:
                    raise ContentChangedError('建立 G2 验收影像时，隔离副本发生变化')
                content = capture_content(path, sha256, identity)
                if content.mask_identity != mask_identity:
                    raise ContentChangedError('建立 G2 验收掩膜时，隔离副本发生变化')
                verified[identity_pair] = content
            fields = verified[identity_pair].fields()
            for field, value in fields.items():
                setattr(image, field, value)
            account.update({f'{period}Version': fields['content_version'], f'{period}Digest': fields['content_sha256'],
                            f'{period}Mask': fields['content_mask_sha256']})
        await db.commit()

    server._write_json(scratch.parent / 'inputs.json', [
        {key: value for key, value in account.items() if key not in {'phone', 'password'}} for account in accounts
    ])
    return accounts


def create_runtime():
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime

    return DockerRuntime(WorkerConfig.read(RUNTIME_PROFILES))


async def work(sessions, worker, directory):
    from model_worker.heartbeat import worker_heartbeat

    async with worker_heartbeat(sessions, worker.worker_id, runtime=worker.runtime):
        while not (directory / 'halt').exists() and not (directory / 'stop').exists():
            if not await worker.run_once():
                await asyncio.sleep(0.15)
    (directory / 'halted').touch()


@contextmanager
def observe(events, engine, directory):
    from sqlalchemy.ext.asyncio import AsyncSession

    from services.binary_change import submissions as binary
    from services.change import submissions as comparison
    from services.identification import admission
    from services.image import inputs
    from services.inference.queue import QueuedInferenceRuntime

    timing = defaultdict(lambda: defaultdict(float))

    def record():
        context = request_context.get()
        if context is not None and context['method'] == 'POST' and context['business'] in {'identification', 'classification', 'binary'}:
            return timing[context['requestId']]
        return None

    def measured(call, name):
        if iscoroutinefunction(call):
            @wraps(call)
            async def async_call(*args, **kwargs):
                started = perf_counter()
                try:
                    result = await call(*args, **kwargs)
                    if name == 'commit' and record() is not None:
                        events.emit('committed')
                    return result
                finally:
                    if (row := record()) is not None:
                        row[name] += (perf_counter() - started) * 1000

            return async_call

        @wraps(call)
        def sync_call(*args, **kwargs):
            started = perf_counter()
            result = call(*args, **kwargs)
            if (row := record()) is not None:
                row[name] += (perf_counter() - started) * 1000
                if name == 'files':
                    row['raster'] += result.raster_check_ms
                    row['mask'] += result.mask_check_ms
            return result

        return sync_call

    def begin_sql(connection, cursor, statement, parameters, context, many):
        context.g2_sql_started = perf_counter()

    def finish_sql(connection, cursor, statement, parameters, context, many):
        if (row := record()) is None:
            return
        duration = (perf_counter() - context.g2_sql_started) * 1000
        row['sqlCount'] += 1
        if ('FOR UPDATE' in statement or 'FOR SHARE' in statement or 'FOR KEY SHARE' in statement
                or 'pg_advisory_xact_lock' in statement):
            row['lockSql'] += duration
        elif statement.startswith('INSERT'):
            row['insertSql'] += duration
            if statement.startswith('INSERT INTO inference_jobs'):
                row['jobInsert'] += duration
        else:
            row['otherSql'] += duration

    schedule = comparison.schedule_change_orchestration

    def schedule_without_http_context(*args, **kwargs):
        token = request_context.set(None)
        try:
            return schedule(*args, **kwargs)
        finally:
            request_context.reset(token)

    with ExitStack() as cleanup:
        for label, callback in [('before_cursor_execute', begin_sql), ('after_cursor_execute', finish_sql)]:
            event.listen(engine, label, callback)
            cleanup.callback(event.remove, engine, label, callback)
        for module, attribute, label in (
            (AsyncSession, 'commit', 'commit'), (engine.pool, 'connect', 'pool'), (inputs, '_prepare_input', 'files'),
            (QueuedInferenceRuntime, 'resolve_model', 'resolve'), (QueuedInferenceRuntime, 'stage', 'stage'),
            (binary, 'resolve_model', 'resolve'), (binary, 'prepare_version_assets', 'prepare'),
            (admission, 'prepare_classifications', 'prepare'), (comparison, 'prepare_classifications', 'prepare'),
            (admission, 'lock_inputs', 'imageLock'), (comparison, 'lock_inputs', 'imageLock'),
            (binary, 'lock_inputs', 'imageLock'),
        ):
            cleanup.enter_context(patch.object(module, attribute, measured(getattr(module, attribute), label)))
        cleanup.enter_context(patch.object(comparison, 'schedule_change_orchestration', schedule_without_http_context))
        try:
            yield
        finally:
            server._write_json(directory / 'timing.json', timing)


def read_round_record(directory, name):
    path = directory / name
    if path.resolve().parent != directory or not path.is_file():
        raise ValueError(f'找不到目录内的本轮 G2 {name}，请在 stop 前运行 audit')
    record = json.loads(path.read_text(encoding='utf-8'))
    if not isinstance(record, dict):
        raise ValueError(f'本轮 G2 {name} 格式错误')
    return record


def export_ledger(directory):
    directory = directory.resolve()
    if (server.ROOT / '.tmp').resolve() not in directory.parents:
        raise ValueError('--directory 必须位于后端仓库 .tmp 下')
    state = read_round_record(directory, 'state.json')
    run_id = state.get('runId')
    if not isinstance(run_id, str) or not re.fullmatch(r'[0-9a-f]{32}', run_id):
        raise ValueError('G2 运行号必须为 32 位小写十六进制字符')
    database_name = DATABASE_PREFIX + run_id
    if state.get('database') != database_name:
        raise ValueError('G2 验收库名与本轮隔离库不一致')
    fixture = read_round_record(directory, 'fixture.json')
    if fixture.get('runId') != run_id or fixture.get('inferenceBoundary') not in (QUEUE_ONLY, DOCKER_GPU):
        raise ValueError('fixture.json 与本轮 G2 夹具不符')

    environment = {**dotenv_values(server.ROOT / '.env', interpolate=False), **os.environ}
    configured = postgres_url(environment.get('DATABASE_URL') or '', environment)
    target = configured.set(database=database_name, port=configured.port or 5432)
    ledger = {'runId': run_id}
    with closing(server._connect(target)) as db:
        db.set_session(readonly=True, isolation_level='REPEATABLE READ')
        verify_postgres_connection(db, database_name, run_id=run_id)
        with db.cursor() as cursor:
            for key, query in LEDGER_QUERIES.items():
                cursor.execute(query)
                columns = [column[0] for column in cursor.description]
                ledger[key] = [dict(zip(columns, row, strict=True)) for row in cursor.fetchall()]

    destination = directory / 'ledger.json'
    with TemporaryDirectory(prefix='ledger-', dir=directory) as scratch:
        temporary = Path(scratch) / destination.name
        temporary.write_text(json.dumps(ledger, default=str, ensure_ascii=False) + '\n', encoding='utf-8')
        temporary.replace(destination)
    return destination


def main():
    parser = ArgumentParser(description=__doc__, epilog=(
        '在本轮目录创建 halt 后，Worker 完成本次在途作业并写入 halted。'
        '用 audit 从隔离库只读导出 ledger.json，再用 stop 关闭服务并清理隔离资源。'
    ))
    parser.add_argument('command', choices=('serve', 'audit', 'stop', 'check'))
    parser.add_argument('--directory', required=True, type=Path)
    parser.add_argument('--port', type=int, default=8258)
    parser.add_argument('--accounts', type=int, choices=(3, 158), default=158)
    parser.add_argument('--scenario', choices=('small', 'whole'), default='small')
    parser.add_argument('--timing', choices=('on', 'off'), default='on')
    parser.add_argument('--before-image', type=Path)
    parser.add_argument('--after-image', type=Path)
    parser.add_argument('--gpu', action='store_true', help='使用真实模型和 Docker GPU 执行已受理任务')
    parser.set_defaults(upload_bytes=None, geoserver_loopback_port=None)
    args = parser.parse_args()
    if args.command == 'audit':
        try:
            output = export_ledger(args.directory)
        except (OSError, RuntimeError, ValueError) as error:
            parser.error(str(error))
        print(f'已从本轮 G2 隔离库导出 {output}')
        return
    if args.command == 'serve':
        os.environ['DEBUG'] = 'false'
    fixture = server.ServerFixture(seed_accounts, create_runtime, work, observe, args.gpu,
                                  DOCKER_GPU if args.gpu else QUEUE_ONLY)
    server.run(parser, args, fixture=fixture)


if __name__ == '__main__':
    main()
