import hashlib
import json
from uuid import uuid4

import numpy as np
import rasterio

from schemas.model.classification import inference_parameters
from services.identification.identity import ResultIdentity
from utils.gis.classification_storage import RasterGrid, write_classification_result


def seed_legacy_result(env, *, status, model_id=11):
    result_id = uuid4().hex
    with rasterio.open(env.source, "r+") as source:
        source.crs = "EPSG:4326"
        source.transform = rasterio.transform.from_origin(121, 32, 0.00001, 0.00001)
    identity = ResultIdentity(
        user_id=env.user.id,
        image_content_sha256=hashlib.sha256(env.source.read_bytes()).hexdigest(),
        weight_content_sha256=hashlib.sha256(b"historical weight").hexdigest(),
        inference_parameters=inference_parameters(),
    )
    with rasterio.open(env.source) as source:
        grid = RasterGrid(source.width, source.height, source.crs, source.transform)
        valid = (source.read_masks(1) > 0).astype(np.uint8)
        bounds = source.bounds
    files = write_classification_result(env.root / "results", result_id, grid, valid, valid)
    snapshot = {
        "image": {"id": env.image_id, "name": "计算时影像"},
        "model": {"id": model_id, "name": "旧识别模型"},
    }
    with env.connection.cursor() as cursor:
        cursor.execute(
            """
            INSERT INTO classification_results (
                id, user_id, source_image_id, source_snapshot, status, identity_sha256,
                image_content_sha256, weight_content_sha256, inference_parameters,
                classification_scheme_version, pipeline_version, grid_policy_version,
                started_at, heartbeat_at, lease_expires_at, lease_owner, created_at,
                completed_at, classes_path, valid_mask_path, crs, transform, raster_width,
                raster_height, resolution, bounds
            ) VALUES (
                %s, %s, %s, %s::json, %s, %s, %s, %s, %s::json, %s, %s, %s,
                NOW() - INTERVAL '1 day', NOW() - INTERVAL '1 day', NOW() - INTERVAL '1 day',
                'legacy-test', NOW(), CASE WHEN %s = 'SUCCEEDED' THEN NOW() END,
                %s, %s, %s, %s::json, %s, %s, %s::json, %s::json
            )
            """,
            (result_id, env.user.id, env.image_id, json.dumps(snapshot), status, identity.sha256(),
             identity.image_content_sha256, identity.weight_content_sha256,
             json.dumps(dict(identity.inference_parameters)), identity.classification_scheme_version,
             identity.pipeline_version, identity.grid_policy_version, status,
             str(files.classes_path), str(files.valid_mask_path), str(grid.crs),
             json.dumps(list(grid.transform)[:6]), grid.width, grid.height,
             json.dumps([grid.transform.a, -grid.transform.e]), json.dumps(list(bounds))),
        )
    return result_id
