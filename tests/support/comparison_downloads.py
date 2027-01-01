import json
from datetime import datetime, timezone

import numpy as np
import pytest
import rasterio
from affine import Affine
from PIL import Image

REQUEST_ID = "90f0bdba-6b7e-4a45-a078-dce12340f6d2"
TRANSFORM = Affine(10, 0, 100, 0, -10, 200)


@pytest.fixture
def download_case(inference_env):
    from models.change_results import ChangeRequest, ChangeResult
    from services.change.artifacts import ARTIFACT_VERSION

    env = inference_env
    matrix = [[0] * 6 for _ in range(6)]
    metadata = {
        "artifact_version": ARTIFACT_VERSION,
        "transition_geotiff": {"filename": "transition.tif", "media_type": "image/tiff"},
        "visualization_png": {"filename": "visualization.png", "media_type": "image/png"},
        "legend": {"filename": "legend.json", "media_type": "application/json"},
    }
    async def save_result():
        now = datetime.now(timezone.utc)
        async with env.sessions.begin() as db:
            row = ChangeResult(
                request_id=REQUEST_ID, user_id=env.user.id, calculation_version="fixture", grid_policy_version="fixture",
                lease_owner="fixture", phase="SUCCEEDED", status="SUCCEEDED", mapping_status="SUCCEEDED",
                started_at=now, heartbeat_at=now, calculated_at=now, matrix_m2=matrix, artifact_metadata=metadata,
            )
            db.add(row)
            await db.flush()
            db.add(ChangeRequest(request_id=REQUEST_ID, user_id=env.user.id,
                                 change_result_id=row.id, request_fingerprint="a" * 64))
            return row.id

    result_id = env.client.portal.call(save_result)
    directory = env.root / "artifacts" / str(result_id)
    directory.mkdir(parents=True)
    with rasterio.open(
        directory / "transition.tif", "w", driver="GTiff", width=2, height=1,
        count=1, dtype="uint8", crs="EPSG:3857", transform=TRANSFORM, nodata=255,
    ) as dataset:
        dataset.write(np.array([[1, 255]], dtype=np.uint8), 1)
    Image.new("RGBA", (2, 1), (230, 25, 75, 255)).save(directory / "visualization.png")
    (directory / "legend.json").write_text(
        json.dumps({"classification_scheme_version": "land-cover-6/v1",
                    "nodata_value": 255, "transitions": [{"code": 1, "color": "#e6194b"}]}),
        encoding="utf-8",
    )
    return env, result_id, directory
