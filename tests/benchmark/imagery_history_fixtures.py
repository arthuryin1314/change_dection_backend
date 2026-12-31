"""Bind copied A2 rasters to independently owned records in a disposable DB."""

from datetime import date, datetime, timezone
from hashlib import sha256
from pathlib import Path
from shutil import copyfile
from uuid import uuid4

from affine import Affine
import rasterio

from utils.content_hash import resolve_stable_content_sha256
from utils.gis.classification_storage import RasterGrid, crs_matches_grid


def original_record(image, digest):
    mask_path = Path(image.img_path + '.msk')
    return {'id': image.id, 'name': image.image_name, 'capture_date': image.capture_date.isoformat(),
            'path': image.img_path, 'sha256': digest,
            'mask_sha256': resolve_stable_content_sha256(mask_path)[0] if mask_path.is_file() else None}


async def load_originals(sessions, account):
    from crud.image.records import get_image_by_id

    async with sessions() as db:
        originals = []
        for period in ('before', 'after'):
            image = await get_image_by_id(db, account[f'{period}ImageId'], account['id'])
            digest, _ = resolve_stable_content_sha256(Path(image.img_path))
            originals.append(original_record(image, digest))
    return originals


async def seed_history_assets(sessions, account, config, artifact_root, classification_root, *, scan_before_area=False):
    from crud.image.records import get_image_by_id
    from models.change_results import ChangeRequest, ChangeResult
    from services.change.inputs import ResolvedChangeInputs, ResolvedPeriod
    from services.change.orchestration import _matrix_values
    from services.change.transition_matrix import TransitionMatrixResult
    from services.inference.queue import QUEUED_RUNTIME
    from utils.gis.classification_area import summarize_classification_area_m2

    now = datetime.now(timezone.utc)
    user_id = account['id']
    periods, originals = {}, []
    async with sessions() as db:
        for index, period in enumerate(('before', 'after')):
            image_id = account[f'{period}ImageId']
            row, job = await QUEUED_RUNTIME.submit(db, image_id, account['modelId'], user_id)
            image = await get_image_by_id(db, image_id, user_id)
            if image is None or job.status != 'QUEUED':
                raise ValueError('A2 需要新建的独立影像及作业记录')
            selected = Path(config['classification_dirs'][index])
            folder = classification_root / row.id
            folder.mkdir(parents=True)
            classes, mask = folder / 'classes.tif', folder / 'valid_mask.tif'
            copyfile(selected / classes.name, classes)
            copyfile(selected / mask.name, mask)
            for kind, file in [('classes', classes), ('valid_mask', mask)]:
                digest, _ = resolve_stable_content_sha256(file)
                if digest != config['pair']['inputs'][f'{period}_{kind}_path']['sha256']:
                    raise ValueError(f'分类影像与矩阵样本不一致：{period}_{kind}')
            with rasterio.open(classes) as dataset, rasterio.open(image.img_path) as original:
                row.crs = dataset.crs.to_string()
                row.transform = list(dataset.transform[:6])
                row.raster_width = dataset.width
                row.raster_height = dataset.height
                row.resolution = list(dataset.res)
                row.bounds = list(dataset.bounds)
                image.resolution = dataset.res[0]
                grid = RasterGrid(dataset.width, dataset.height, dataset.crs, dataset.transform)
                if (original.shape != dataset.shape or not original.transform.almost_equals(grid.transform)
                        or not crs_matches_grid(original.crs, grid)):
                    raise ValueError(f'原图与分类图空间网格不一致：{period}')
            row.classes_path, row.valid_mask_path = str(classes), str(mask)
            row.status = 'SUCCEEDED'
            row.completed_at = now
            if scan_before_area and period == 'before':
                row.area_status = 'NOT_COMPUTED'
            else:
                row.area_status = 'SUCCEEDED'
                row.area_completed_at = now
                row.class_area_m2 = summarize_classification_area_m2(classes, mask)
            job.record_success()
            snapshot = {'image': row.source_snapshot['image'] | {'crs': row.crs, 'width': row.raster_width,
                         'height': row.raster_height, 'raster_resolution': row.resolution},
                        'model': row.source_snapshot['model']}
            periods[period] = ResolvedPeriod.from_row(row, snapshot)
            originals.append(original_record(image, row.image_content_sha256))
            # Preparing the next image runs a transaction rollback during source hashing.
            await db.commit()
        matrix_data = config['pair']['matrix'].copy()
        grid = matrix_data['grid']
        matrix_data['grid'] = RasterGrid(grid['width'], grid['height'], grid['crs'], Affine(*grid['transform']))
        matrix = TransitionMatrixResult(**matrix_data)
        metadata = config['pair']['metadata']
        request = str(uuid4())
        values = _matrix_values(ResolvedChangeInputs(**periods), matrix, now) | {
            'status': 'SUCCEEDED', 'phase': 'SUCCEEDED', 'mapping_status': 'SUCCEEDED',
            'completed_at': now, 'artifact_metadata': metadata,
        }
        change = ChangeResult(request_id=request, user_id=user_id, lease_owner='a2-fixture', started_at=now,
                              before_image_id=account['beforeImageId'], after_image_id=account['afterImageId'],
                              before_result_id=periods['before'].id, after_result_id=periods['after'].id,
                              before_identity_sha256=periods['before'].identity_sha256,
                              after_identity_sha256=periods['after'].identity_sha256,
                              submitted_inputs={'model': periods['before'].source_snapshot['model']}, **values)
        db.add(change)
        await db.flush()
        result_root = artifact_root / str(change.id)
        result_root.mkdir(parents=True)
        for file in config['pair']['artifacts'].values():
            asset = Path(file['path'])
            target = result_root / asset.name
            copyfile(asset, target)
            if resolve_stable_content_sha256(target)[0] != file['sha256']:
                raise ValueError(f'制图成果与矩阵样本不一致：{target.name}')
        db.add(ChangeRequest(request_id=request, user_id=user_id, change_result_id=change.id,
                             request_fingerprint=sha256(request.encode()).hexdigest()))
        account.update(historyTitle=account['beforeImageName'], historyResultId=change.id, historyRequestId=request,
                       classificationResultId=periods['before'].id, classificationBounds=matrix.bounds,
                       classificationCrs=str(matrix.grid.crs), beforeResult=periods['before'].id,
                       afterResult=periods['after'].id, beforeIdentity=periods['before'].identity_sha256)
        await db.commit()
    return originals


async def seed_binary_asset(sessions, account, config, originals):
    from models.binary_change_results import BinaryChangeResult
    from models.inference_jobs import InferenceJob
    from models.system_models import SystemModel, SystemModelVersion
    from services.binary_change.artifacts import binary_artifact_path, binary_storage_root

    task_id = uuid4().hex
    source = Path(config['binary']['path'])
    asset = binary_artifact_path(binary_storage_root(), task_id)
    asset.parent.mkdir(parents=True)
    copyfile(source, asset)
    digest, _ = resolve_stable_content_sha256(asset)
    if digest != config['binary']['sha256']:
        raise ValueError('二值影像与固定样本摘要不一致')
    with rasterio.open(asset) as dataset:
        metadata = {'sha256': digest, 'width': dataset.width, 'height': dataset.height, 'nodata': dataset.nodata,
                    'crs': dataset.crs.to_string(), 'transform': list(dataset.transform[:6]),
                    'valid_pixels': config['binary']['valid_pixels'], 'changed_pixels': config['binary']['changed_pixels']}
    async with sessions() as db:
        saved_model = SystemModel(model_name=config['binary']['model'], model_type='change-detection')
        db.add(saved_model)
        await db.flush()
        version = SystemModelVersion(model_id=saved_model.id, version=config['binary']['version'], status='OFFLINE',
                                     framework='pytorch', input_description='A2 已归档二值成果',
                                     code_config_sha256='0' * 64, weight_sha256='0' * 64)
        db.add(version)
        await db.flush()
        model = {'id': saved_model.id, 'version_id': version.id, 'threshold': 0.5,
                 'name': saved_model.model_name, 'version': version.version}
        finished_at = datetime.now(timezone.utc)
        db.add(BinaryChangeResult(id=task_id, user_id=account['id'], identity_sha256=digest,
                                 inputs=originals, model=model, artifact=metadata, succeeded_at=finished_at))
        await db.flush()
        job = InferenceJob(id=uuid4().hex, binary_result_id=task_id, version_id=version.id,
                           status='SUCCEEDED', image_path=originals[0]['path'], finished_at=finished_at)
        db.add(job)
        await db.commit()
    account['binaryTaskId'] = task_id
    account.setdefault('historyTitle', account['beforeImageName'])


async def seed_progress_inputs(sessions, account, scratch):
    from models.images import Image
    from services.image.storage import IMAGE_DIR
    from tests.benchmark.server.fixtures import _write_image

    async with sessions() as db:
        for index, period in enumerate(('before', 'after')):
            name = f'A2-{account["alias"]}-progress-{period}'
            path = scratch / IMAGE_DIR / str(account['id']) / f'{name}.tif'
            bounds = _write_image(path, 92, index)
            db.add(Image(user_id=account['id'], image_name=name, capture_date=date(2024 + index, 3, 1),
                         image_type='RGB', resolution=0.8, satellite='A2 progress fixture', img_path=str(path), bbox=bounds))
            account[f'{period}ProgressImageName'] = name
        await db.commit()
