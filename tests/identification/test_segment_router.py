import base64
import io
import os
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pytest
from affine import Affine
from fastapi import FastAPI
from fastapi.testclient import TestClient
from PIL import Image

os.environ.setdefault("DATABASE_URL", "postgresql+asyncpg://user:pass@localhost/test")

from config.db_config import get_db
from router.identification import segment
from services.identification.errors import IdentificationConflictError, IdentificationInvalidError, IdentificationNotFoundError
from utils.gis.classification_result_lock import classification_result_lock
from utils.gis.classification_storage import RasterGrid, write_classification_result
from utils.security.get_user_by_token import get_current_user
from utils.web.exception_handler import register_exception_handlers


pytestmark = pytest.mark.http


def _make_client(runtime=None):
    app = FastAPI()
    app.include_router(segment.router)

    async def database():
        yield SimpleNamespace(rollback=AsyncMock())

    app.dependency_overrides[get_db] = database
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=7)
    if runtime is not None:
        app.dependency_overrides[segment.get_inference_runtime] = lambda: runtime
    return TestClient(app)


def _payload(**updates):
    return {
        "image_id": 1, "model_id": 11, "bbox": "119,30,122,32",
        "width": 3, "height": 2, **updates,
    }


@pytest.fixture
def queued_result(tmp_path):
    grid = RasterGrid(width=2, height=2, crs="EPSG:4326", transform=Affine(1, 0, 120, 0, -1, 32))
    results = write_classification_result(
        tmp_path, "queued", grid, np.array([[0, 5], [0, 5]], dtype=np.uint8),
        np.ones((2, 2), dtype=np.uint8),
    )
    return SimpleNamespace(
        submit=AsyncMock(return_value=(SimpleNamespace(id="queued"), None)),
        wait=AsyncMock(return_value=results),
    )


def test_segment_renders_queued_result_in_requested_bbox_with_class_zero(queued_result):
    response = _make_client(queued_result).post("/api/segment", json=_payload(classes=[0, 0]))
    assert response.status_code == 200, response.text
    data = response.json()["data"]
    assert data["bbox"] == "119,30,122,32"
    assert data["image"].startswith("data:image/png;base64,")
    pixels = Image.open(io.BytesIO(base64.b64decode(data["image"].split(",")[1]))).convert("RGBA")
    assert pixels.size == (3, 2)
    assert list(pixels.getchannel("A").tobytes()) == [0, 180, 0, 0, 180, 0]
    assert queued_result.submit.await_args.args[1:] == (1, 11, 7)
    assert queued_result.wait.await_args.args[1:] == ("queued",)


def test_segment_waits_for_a_writer_in_the_reused_mask_directory(tmp_path, queued_result):
    saved = queued_result.wait.return_value
    mask_directory = tmp_path / "repaired"
    mask_directory.mkdir()
    mask_path = saved.valid_mask_path.replace(mask_directory / saved.valid_mask_path.name)
    selected = Event()

    async def reuse_result(*_args):
        selected.set()
        return replace(saved, valid_mask_path=mask_path)

    queued_result.wait.side_effect = reuse_result
    client = _make_client(queued_result)
    with ThreadPoolExecutor(max_workers=1) as requests:
        with classification_result_lock(mask_directory):
            pending = requests.submit(client.post, "/api/segment", json=_payload())
            assert selected.wait(2)
            with pytest.raises(TimeoutError):
                pending.result(timeout=0.5)
        response = pending.result(timeout=2)

    assert response.status_code == 200, response.text
    encoded = response.json()["data"]["image"].split(",", maxsplit=1)[1]
    with Image.open(io.BytesIO(base64.b64decode(encoded))) as image:
        assert list(image.getchannel("A").tobytes()) == [0, 180, 180, 0, 180, 180]


@pytest.mark.parametrize(("updates", "detail"), [
    ({"srs": "EPSG:999999"}, "地图不支持坐标系 EPSG:999999，请改用其他坐标系"),
    ({"bbox": "0,0,1,1"}, "bbox 与识别结果无重叠"),
])
def test_segment_rejects_unsupported_projection_or_nonoverlapping_bbox(queued_result, updates, detail):
    response = _make_client(queued_result).post("/api/segment", json=_payload(**updates))
    assert response.status_code == 422, response.text
    assert response.json()["detail"] == detail


def test_segment_maps_queued_raster_read_failure_to_500(queued_result):
    queued_result.wait.return_value.classes_path.unlink()
    response = _make_client(queued_result).post("/api/segment", json=_payload())
    assert response.status_code == 500
    assert response.json()["message"] == "系统出现故障，请联系开发人员"
    assert response.json()["data"]["error_code"] == "INTERNAL_ERROR"


@pytest.mark.parametrize(("error", "status", "detail"), [
    (IdentificationNotFoundError, 404, "影像不存在"),
    (IdentificationConflictError, 409, "上次识别任务尚未完成清理，暂时不能重新识别。请稍后再试，长时间未恢复时请联系管理员。"),
    (IdentificationInvalidError, 422, "影像源文件不存在或不可访问"),
    (IdentificationInvalidError, 422, "这个模型暂时没有可用于地物识别的版本。请换一个模型，或联系管理员启用可用版本。"),
])
def test_segment_preserves_queue_submission_errors(error, status, detail):
    runtime = SimpleNamespace(submit=AsyncMock(side_effect=error(detail)), wait=AsyncMock())
    response = _make_client(runtime).post("/api/segment", json=_payload())
    assert response.status_code == status
    assert response.json()["detail"] == detail
    runtime.wait.assert_not_awaited()


def test_segment_endpoint_rejects_invalid_classes():
    client = _make_client()
    register_exception_handlers(client.app)

    response = client.post(
        "/api/segment",
        json={
            "image_id": 1,
            "model_id": 11,
            "bbox": "116.3,39.8,116.5,40.0",
            "width": 800,
            "height": 600,
            "srs": "EPSG:4326",
            "classes": [-1, 6],
        },
    )

    assert response.status_code == 422
    assert response.json() == {
        "code": 422,
        "message": "地物类别编号 -1、6 超出范围，请选择编号为 0～5 的类别",
        "data": {"error_code": "INVALID_FIELD", "field": "classes"},
    }

def test_segment_endpoint_requires_model_id():
    response = _make_client().post(
        "/api/segment",
        json={
            "image_id": 1,
            "bbox": "116.3,39.8,116.5,40.0",
            "width": 800,
            "height": 600,
            "srs": "EPSG:4326",
        },
    )

    assert response.status_code == 422
