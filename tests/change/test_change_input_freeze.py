import os

import pytest

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://user:pass@localhost/test",
)

from services.change.orchestration import _resolved_period


@pytest.mark.parametrize(("submitted_resolution", "expected_resolution"), [
    ({"resolution": "10.0000"},
     {"resolution": "10.0000", "resolution_x": "10.0000", "resolution_y": "10.0000"}),
    ({"resolution": None, "resolution_x": "0.8000", "resolution_y": "1.2000"},
     {"resolution": None, "resolution_x": "0.8000", "resolution_y": "1.2000"}),
])
def test_reused_classification_keeps_metadata_from_change_submission(submitted_resolution, expected_resolution):
    from datetime import datetime, timezone
    from types import SimpleNamespace

    completed_at = datetime.now(timezone.utc)
    row = SimpleNamespace(
        id="classification-result",
        identity_sha256="3" * 64,
        source_image_id=11,
        resolution=[10.0, 10.0],
        crs="EPSG:4528",
        raster_width=100,
        raster_height=80,
        source_snapshot={
            "image": {"id": 11, "name": "识别时旧影像名"},
            "model": {"id": 22, "name": "识别时旧模型名"},
        },
        image_content_sha256="1" * 64,
        weight_content_sha256="2" * 64,
        inference_parameters={"tile_size": 256, "overlap": 32, "package_sha256": "4" * 64},
        classification_scheme_version="land-cover-test",
        pipeline_version="pipeline-test",
        grid_policy_version="grid-test",
        completed_at=completed_at,
        classes_path="classes.tif",
        valid_mask_path="valid-mask.tif",
        area_status="SUCCEEDED",
        class_area_m2=[1, 2, 3, 4, 5, 6],
        area_completed_at=completed_at,
        area_failure_detail=None,
    )
    submitted = {
        "before_image_id": 11,
        "model_id": 22,
        "before": {"name": "变化提交时影像名"},
        "model": {"id": 22, "name": "变化提交时模型名", "version": "1.0", "version_id": 50},
        "snapshot_metadata": {
            "before": {
                "name": "变化提交时影像名",
                "capture_date": "2024-05-01",
                "satellite": "Sentinel-2",
                **submitted_resolution,
            },
        },
    }

    period = _resolved_period(row, submitted, "before")

    assert period.snapshot["source_model_id"] == 22
    assert "weight_content_sha256" not in period.snapshot
    assert period.snapshot["inference_parameters"] == {"tile_size": 256, "overlap": 32}
    assert period.snapshot["source"] == {
        "image": {
            "id": 11,
            "name": "变化提交时影像名",
            "capture_date": "2024-05-01",
            "satellite": "Sentinel-2",
            **expected_resolution,
            "raster_resolution": [10.0, 10.0],
            "crs": "EPSG:4528",
            "width": 100,
            "height": 80,
        },
        "model": {"id": 22, "name": "变化提交时模型名", "version": "1.0", "version_id": 50},
    }


def test_versioned_submission_without_image_snapshot_metadata_uses_the_result_grid():
    from datetime import datetime, timezone
    from types import SimpleNamespace

    completed_at = datetime.now(timezone.utc)
    row = SimpleNamespace(
        id="classification-result",
        identity_sha256="3" * 64,
        source_image_id=11,
        source_snapshot=None,
        image_content_sha256="1" * 64,
        weight_content_sha256="2" * 64,
        inference_parameters={},
        classification_scheme_version="land-cover-test",
        pipeline_version="pipeline-test",
        grid_policy_version="grid-test",
        completed_at=completed_at,
        classes_path="classes.tif",
        valid_mask_path="valid-mask.tif",
        area_status="SUCCEEDED",
        class_area_m2=[1, 2, 3, 4, 5, 6],
        area_completed_at=completed_at,
        area_failure_detail=None,
        resolution=None,
        crs="EPSG:4528",
        raster_width=100,
        raster_height=80,
    )

    period = _resolved_period(
        row,
        {
            "before_image_id": 11,
            "model_id": 22,
            "before": {"name": "legacy"},
            "model": {"id": 22, "name": "版本化模型", "version": "1.0", "version_id": 50},
        },
        "before",
    )

    image = period.snapshot["source"]["image"]
    assert image["name"] is None
    assert image["capture_date"] is None
    assert image["satellite"] is None
    assert image["resolution"] is None
    assert image["resolution_x"] is None
    assert image["resolution_y"] is None
    assert image["raster_resolution"] is None
    assert image["crs"] == "EPSG:4528"
    assert image["width"] == 100
    assert image["height"] == 80
