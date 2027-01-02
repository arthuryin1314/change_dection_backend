"""Disposable accounts, synthetic imagery and a controlled container boundary."""

import asyncio
from contextlib import suppress
from datetime import date
from io import BytesIO
from pathlib import Path
from secrets import token_hex
from time import monotonic
from uuid import uuid4

import numpy as np
import rasterio
from rasterio.transform import from_origin
from rasterio.warp import transform_bounds

from tests.support.model_package_fixtures import package_bytes, valid_manifest


MODEL_LABEL = 'A1 合成地物模型'


class SyntheticContainer:
    """Stand in for Docker only; the actual queue and inference worker still run."""

    def prepare_inference(self, manifest, dependency_sha256, image_digest):
        return image_digest, 'synthetic-fixture'

    def validate(self, manifest, image_digest, workspace, name, *, source_path, cleanup_on_exit, on_inference_started):
        on_inference_started()
        output = workspace / 'output'
        output.mkdir()
        with rasterio.open(source_path) as source:
            data = np.where(source.read_masks(1) > 0, source.read(1) // 42, 255).astype(np.uint8)
            profile = dict(source.profile, count=1, nodata=255)
            with rasterio.open(output / 'mask.tif', 'w', **profile) as target:
                target.write(data, 1)
        return {'valid_pixels': int(np.count_nonzero(data != 255))}, 'synthetic-fixture'

    def cleanup(self, name):
        pass


async def _seed_model(db, store):
    from models.system_models import SystemModel, SystemModelVersion
    from services.model.packages import parse_model_package

    model = SystemModel(model_type='land-cover', model_name=MODEL_LABEL)
    db.add(model)
    await db.flush()
    manifest = valid_manifest()
    with parse_model_package(BytesIO(package_bytes(manifest))) as package:
        version = SystemModelVersion(
            model_id=model.id, version=package.manifest.version, status='AVAILABLE',
            framework='pytorch', input_description='A1 synthetic raster; no GPU model',
            input_bands=manifest['input_bands'], resource_requirements=manifest['resources'],
            code_config_sha256=package.code_config_sha256, weight_sha256=package.weight_sha256,
            package_sha256=package.package_sha256, dependency_sha256=package.dependency_sha256,
            manifest_sha256=package.manifest_sha256, manifest=manifest,
            image_digest=f'fixture@sha256:{package.package_sha256}',
            storage_key=store.put(package.assets),
            asset_index=[{'path': asset.path, 'sha256': asset.sha256, 'size': asset.size, 'kind': asset.kind}
                         for asset in package.assets],
        )
    db.add(version)
    await db.flush()
    model.production_version_id = version.id
    return model.id


def _write_image(path: Path, index: int, period: int) -> list[float]:
    path.parent.mkdir(parents=True, exist_ok=True)
    row, column = np.indices((64, 64))
    red = (1 + 42 * ((column // 16 + row // 16 + index + period) % 6)).astype(np.uint8)
    channels = np.stack((red, np.roll(red, 16, axis=0), np.roll(red, 16, axis=1)))
    channels[:, :2, :] = 0
    with rasterio.open(path, 'w', driver='GTiff', count=3, dtype='uint8', width=64, height=64,
                       crs='EPSG:4326', transform=from_origin(120.9, 32.0, 0.00001, 0.00001), nodata=0) as raster:
        raster.write(channels)
        return list(raster.bounds)


async def seed_accounts(sessions, store, count, scratch, whole_images=None, *, seed_model=None):
    from models.images import Image
    from models.users import User
    from services.image.storage import IMAGE_DIR
    from utils.security.passwords import get_password_hash

    # One disposable secret for the fixture, with independent database identities and browser sessions.
    password = 'A1-' + token_hex(8)
    password_hash = get_password_hash(password)
    whole_metadata = []
    for source in whole_images or ():
        with rasterio.open(source) as raster:
            if raster.crs is None or not raster.crs.is_projected:
                raise ValueError('A2 整图样本须具有投影坐标系以记录米制分辨率')
            bbox = list(transform_bounds(raster.crs, 'EPSG:4326', *raster.bounds))
            resolution_m = raster.res[0] * raster.crs.linear_units_factor[1]
            whole_metadata.append((bbox, resolution_m))
    async with sessions() as db:
        model_id = await (seed_model or _seed_model)(db, store)
        users = [User(username=f'A1-u{index:03d}', phone=f'13958{index:06d}',
                      password=password_hash, is_admin=False) for index in range(1, count + 1)]
        db.add_all(users)
        await db.flush()
        accounts = []
        for index, user in enumerate(users, start=1):
            alias = f'u{index:03d}'
            account = {'alias': alias, 'phone': user.phone, 'password': password, 'id': user.id,
                       'modelId': model_id, 'modelLabel': MODEL_LABEL}
            images = []
            for stage, period in enumerate(('before', 'after')):
                name = f'A1-{alias}-{period}'
                path = scratch / IMAGE_DIR / str(user.id) / f'{name}.tif'
                if whole_images is None:
                    bbox = _write_image(path, index, stage)
                else:
                    source = whole_images[stage]
                    path.parent.mkdir(parents=True, exist_ok=True)
                    path.hardlink_to(source)
                    overview = source.with_suffix(source.suffix + '.ovr')
                    if overview.is_file():
                        path.with_suffix(path.suffix + '.ovr').hardlink_to(overview)
                    bbox, resolution_m = whole_metadata[stage]
                image = Image(user_id=user.id, image_name=name, capture_date=date(2024 + stage, 3, 1),
                              image_type='RGB', resolution=0.8 if whole_images is None else resolution_m,
                              satellite='A1 synthetic' if whole_images is None else 'A2 原图', img_path=str(path), bbox=bbox)
                db.add(image)
                images.append(image)
                account[f'{period}ImageName'] = name
            await db.flush()
            accounts.append(account | {'ownerImageName': images[0].image_name,
                                       'beforeImageId': images[0].id, 'afterImageId': images[1].id})
        await db.commit()
    return accounts


async def prepare_history(sessions, account):
    from crud.change.results import get_by_id
    from schemas.change.contracts import CreateChangeResultRequest
    from services.change.submissions import create_change_result
    from services.inference.queue import QUEUED_RUNTIME

    payload = CreateChangeResultRequest(request_id=uuid4(), model_id=account['modelId'],
                                        before_image_id=account['beforeImageId'], after_image_id=account['afterImageId'])
    async with sessions() as db:
        result = await create_change_result(db, account['id'], payload, QUEUED_RUNTIME)
    deadline = monotonic() + 30
    while monotonic() < deadline:
        async with sessions() as db:
            row = await get_by_id(db, result['result_id'])
            if row.status == 'SUCCEEDED' and row.before_result_id is not None:
                account.update(historyTitle=account['beforeImageName'], historyResultId=row.id,
                               historyRequestId=row.request_id, classificationResultId=row.before_result_id)
                return
            if row.status == 'FAILED':
                raise RuntimeError(f'A1 已有成果准备失败：{row.error_code}')
        await asyncio.sleep(0.05)
    raise RuntimeError('A1 已有成果准备超时')


async def prepare_mapped_history(sessions, store, scratch, account):
    """Prepare the saved comparison and mapping files with a temporary synthetic inference worker."""
    from inference_worker.worker import InferenceWorker
    from models.change_results import ChangeResult

    worker = InferenceWorker(sessions, store, SyntheticContainer(), scratch / "jobs",
                             scratch / "classifications")

    async def run_classifications():
        while True:
            if not await worker.run_once():
                await asyncio.sleep(0.05)

    classification_worker = asyncio.create_task(run_classifications())
    try:
        await prepare_history(sessions, account)
        async with asyncio.timeout(30):
            while True:
                async with sessions() as db:
                    result = await db.get(ChangeResult, account["historyResultId"])
                    if result.mapping_status == "SUCCEEDED":
                        break
                    assert result.mapping_status != "FAILED", result.error_code
                await asyncio.sleep(0.05)
    finally:
        classification_worker.cancel()
        with suppress(asyncio.CancelledError):
            await classification_worker
