"""Disposable real Web and PostGIS fixture for notification browser acceptance."""

import asyncio
from contextlib import nullcontext, suppress
from datetime import date, datetime, timedelta, timezone
import json
import os
import socket

from sqlalchemy import select

from tests.acceptance.ticket99_pdf_fixture import seed_results
from tests.benchmark.server import __main__ as benchmark
from tests.benchmark.server.fixtures import SyntheticContainer, _write_image
from tests.support.binary_change import BinaryContainers
from tests.support.postgres import require_isolated_postgres


async def control(scratch, accounts, request):
    from config.db_config import AsyncSessionLocal
    from models.notifications import OperationNotification
    from services.notifications.operations import finish_operation, register_operation

    user = accounts[0]
    async with AsyncSessionLocal.begin() as db:
        action = request['action']
        if action == 'issue':
            for sample in request['samples']:
                kind = sample.get('kind', 'classification_change')
                operation_id = await register_operation(db, operation_type=kind, initiator_id=user['id'])
                assert await finish_operation(
                    db, operation_type=kind, operation_id=operation_id, outcome=sample['outcome'],
                    title=sample['title'], reason=sample.get('reason'),
                    target_id=sample.get('target'),
                )
            return True
        if action == 'inventory':
            notices = await db.scalars(select(OperationNotification).order_by(OperationNotification.id))
            return [{
                'id': item.id, 'operation': str(item.operation_id), 'type': item.operation_type,
                'recipient': item.recipient_id, 'outcome': item.outcome, 'title': item.title,
                'target': item.target_id, 'reason': item.reason, 'unread': item.read_at is None,
            } for item in notices]
        if action == 'damage_binary':
            from services.binary_change.artifacts import binary_artifact_path, binary_storage_root

            artifact = binary_artifact_path(binary_storage_root(), user['binaryTaskId']).resolve()
            assert artifact.is_relative_to(scratch)
            artifact.unlink()
            return True
        if action == 'expire_export':
            from models.change_zip_exports import ChangeZipExport
            from models.exports import VectorExport

            model = {'zip': ChangeZipExport, 'vector': VectorExport}[request['kind']]
            exported = await db.get(model, request['id'])
            assert exported is not None and exported.user_id == user['id'] and exported.status == 'ready'
            exported.expires_at = datetime.now(timezone.utc) - timedelta(seconds=1)
            return True
        raise ValueError(action)


async def work(worker, directory, scratch, accounts):
    command = directory / 'command.json'
    while not (directory / 'stop').exists():
        if command.exists():
            request = json.loads(command.read_text(encoding='utf-8'))
            command.unlink()
            try:
                result = await control(scratch, accounts, request)
            except Exception as error:
                result = {'error': f'{type(error).__name__}: {error}'}
            benchmark._write_json(directory / 'response.json', result)
        if not await worker.run_once():
            await asyncio.sleep(0.03)


async def serve(directory, scratch, listener, events, args, _fixture=None):
    require_isolated_postgres(os.environ)
    os.environ.update(PDF_EXPORT_DIR=str(scratch / 'pdf'), VECTOR_EXPORT_DIR=str(scratch / 'vector'),
                      CHANGE_ZIP_EXPORT_DIR=str(scratch / 'zip'), NO_PROXY='localhost,127.0.0.1')
    from main import app
    accounts = []

    async def seed(*params):
        if not accounts:
            accounts.extend(await seed_results(*params))
            from config.db_config import AsyncSessionLocal
            from models.images import Image
            from services.image.storage import IMAGE_DIR

            user = accounts[0]
            filename = scratch / IMAGE_DIR / str(user['id']) / 'f4-identification.tif'
            async with AsyncSessionLocal.begin() as db:
                image = Image(user_id=user['id'], image_name='F4 单期独立样本', img_path=str(filename),
                              bbox=_write_image(filename, 11, 0), image_type='RGB',
                              capture_date=date(2025, 3, 1), resolution=0.8, satellite='F4 synthetic')
                db.add(image)
                await db.flush()
                user['identificationImageId'] = image.id
        return accounts

    class BrowserContainer(SyntheticContainer):
        def validate(self, manifest, image_digest, workspace, name, **options):
            if 'source_paths' in options:
                return BinaryContainers().validate(manifest, image_digest, workspace, name, **options)
            if (directory / 'fail-inference').exists():
                from model_worker.runtime import RuntimeFailure

                raise RuntimeFailure('TIMEOUT', 'F4 受控推理超时')
            return super().validate(manifest, image_digest, workspace, name, **options)

    async def run(_sessions, worker, folder):
        await work(worker, folder, scratch, accounts)

    async def restart():
        while not (directory / 'stop').exists():
            if (directory / 'restart').exists():
                (directory / 'stop').touch()
                return
            await asyncio.sleep(0.02)

    fixture = benchmark.ServerFixture(seed, BrowserContainer, run, lambda *_: nullcontext(), True,
                                      'synthetic-containers-with-real-web-and-database')
    original_lifespan = app.router.lifespan_context
    address = listener.getsockname()
    listener.close()
    round_no = 0
    while True:
        round_no += 1
        watchdog = asyncio.create_task(restart())
        try:
            app.router.lifespan_context = original_lifespan
            with socket.socket() as server_socket:
                server_socket.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
                server_socket.bind(address)
                await start_benchmark(directory, scratch, server_socket, events, args, fixture)
        finally:
            watchdog.cancel()
            with suppress(asyncio.CancelledError):
                await watchdog
        if not (directory / 'restart').exists():
            break
        (directory / 'restart').unlink()
        (directory / 'stop').unlink()
        benchmark._write_json(directory / 'restarted.json', {'round': round_no + 1})


start_benchmark = benchmark._serve


if __name__ == '__main__':
    benchmark._serve = serve
    benchmark.main()
