import os
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import ANY, AsyncMock, Mock, patch

os.environ.setdefault(
    "DATABASE_URL",
    "postgresql+asyncpg://user:pass@localhost/test",
)

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from config.db_config import get_db
from crud.change import results as crud_results
from router.change import routes as change_results
from schemas.change.contracts import CreateChangeResultRequest
from services.change import report, results, submissions
from utils.security.get_user_by_token import get_current_user


pytestmark = pytest.mark.http


REQUEST_ID = "90f0bdba-6b7e-4a45-a078-dce12340f6d2"
RETRY_ID = "16328ca2-acde-4f57-a8f5-201cbeec84f1"


class FakeDatabase:
    def __init__(self):
        self.commits = 0
        self.rollbacks = 0

    async def commit(self):
        self.commits += 1

    async def rollback(self):
        self.rollbacks += 1

    async def close(self):
        pass

    async def scalar(self, _statement):
        return None

    @asynccontextmanager
    async def begin_nested(self):
        yield


@pytest.fixture(autouse=True)
def available_submission_account(monkeypatch):
    monkeypatch.setattr(submissions, "get_user_by_id", AsyncMock(return_value=SimpleNamespace(id=7)))
    monkeypatch.setattr(submissions, "prepare_inputs", AsyncMock(return_value=()))
    monkeypatch.setattr(submissions, "prepare_classifications", AsyncMock(return_value=SimpleNamespace(
        identities=(), artifact_check_ms=0,
    )))
    monkeypatch.setattr(crud_results, "has_request_record", AsyncMock(return_value=False))
    monkeypatch.setattr(crud_results, "has_merged_request", AsyncMock(return_value=False))
    monkeypatch.setattr(crud_results, "get_bound_submission", AsyncMock(return_value=None))
    monkeypatch.setattr(crud_results, "get_request_binding", AsyncMock(return_value=None))
    monkeypatch.setattr(crud_results, "try_insert_request_binding", AsyncMock())
    monkeypatch.setattr(results.crud_jobs, "get_classification_progress", AsyncMock(return_value={}))
    monkeypatch.setattr(results, "get_availability", AsyncMock(return_value="ONLINE"))
    monkeypatch.setattr(results, "latest_comparison_attempt", AsyncMock(return_value=None))
    monkeypatch.setattr(submissions, "latest_comparison_attempt", AsyncMock(return_value=None))
    from crud.model import catalog
    from services.model import task_versions
    from services.model.availability import VersionDecision

    monkeypatch.setattr(catalog, "get_models_and_versions", AsyncMock(return_value=({}, {})))
    monkeypatch.setattr(catalog, "get_model_and_version", AsyncMock(return_value=(None, None)))
    monkeypatch.setattr(task_versions, "inspect_version", AsyncMock(return_value=VersionDecision("CURRENT")))


def _client(user_id=7):
    database = FakeDatabase()

    async def override_db():
        yield database

    app = FastAPI()
    app.include_router(change_results.router)
    app.dependency_overrides[get_db] = override_db
    app.dependency_overrides[get_current_user] = lambda: SimpleNamespace(id=user_id)
    return TestClient(app), database


def _payload(request_id=REQUEST_ID):
    return {
        "request_id": request_id,
        "before_image_id": 1,
        "after_image_id": 2,
        "model_id": 11,
    }


def _submitted():
    return {
        "before_image_id": 1,
        "after_image_id": 2,
        "model_id": 11,
        "before": {"result_id": "before-result", "identity_sha256": "a" * 64},
        "after": {"result_id": "after-result", "identity_sha256": "b" * 64},
        "model": {"id": 11, "name": "分类模型", "version": "1.0.0", "version_id": 31},
        "analysis_contract": {
            "calculation_version": "transition-matrix-v2",
            "grid_policy_version": "aligned-grid-v1",
        },
    }


def _legacy_submitted():
    return {
        "before_image_id": 1,
        "after_image_id": 2,
        "model_id": 11,
        "before": {"path": "uploads/images/before.tif"},
        "after": {"path": "uploads/images/after.tif"},
        "model": {"weight_path": "uploads/model_assets/weights.pth"},
    }


def _binding(**values):
    fields = {"before_source": None, "after_source": None, "retry_of_request_id": None, "selection": None}
    return SimpleNamespace(**(fields | values))


def _row(**overrides):
    now = datetime(2026, 9, 10, tzinfo=timezone.utc)
    values = {
        "id": 41,
        "request_id": REQUEST_ID,
        "user_id": 7,
        "status": "PROCESSING",
        "phase": "PREPARING",
        "lease_owner": "owner",
        "started_at": now,
        "heartbeat_at": now,
        "completed_at": None,
        "before_image_id": 1,
        "after_image_id": 2,
        "before_result_id": None,
        "before_identity_sha256": None,
        "after_result_id": None,
        "after_identity_sha256": None,
        "submitted_inputs": _submitted(),
        "error_http_status": None,
        "error_code": None,
        "error_message": None,
        "error_data": None,
    }
    values.update(overrides)
    return SimpleNamespace(**values)


def _succeeded():
    row = _row(
        status="SUCCEEDED",
        phase="SUCCEEDED",
        completed_at=datetime(2026, 9, 10, tzinfo=timezone.utc),
        before_result_id="before-result",
        before_identity_sha256="a" * 64,
        after_result_id="after-result",
        after_identity_sha256="b" * 64,
        before_snapshot={"result_id": "before-result", "identity_sha256": "a" * 64},
        after_snapshot={"result_id": "after-result", "identity_sha256": "b" * 64},
        matrix_m2=[[0.0] * 6 for _ in range(6)],
        common_valid_area_m2=1.0,
        crs="EPSG:4528",
        transform=[1, 0, 0, 0, -1, 1],
        raster_width=1,
        raster_height=1,
        bounds=[0, 0, 1, 1],
        before_window=None,
        after_window=None,
        calculation_version="transition-matrix-v2",
        grid_policy_version="aligned-grid-v1",
        analysis_identity_sha256="c" * 64,
        analysis_metadata={"alignment_mode": "DIRECT"},
        calculated_at=datetime(2026, 9, 10, tzinfo=timezone.utc),
    )
    return row


def test_stop_mapping_cannot_read_another_accounts_history(monkeypatch):
    client, _ = _client(user_id=8)
    owner_lock = AsyncMock(return_value=True)
    monkeypatch.setattr('services.change.mapping_actions.lock_recipient', owner_lock)
    owned_history = AsyncMock(return_value=None)
    monkeypatch.setattr(crud_results, "get_history_by_id", owned_history)

    response = client.post("/api/change-results/history/41/mapping/stop", json={
        "expected_mapping_attempt_id": REQUEST_ID,
    })

    assert response.status_code == 404
    owner_lock.assert_awaited_once_with(ANY, 8)
    owned_history.assert_awaited_once_with(ANY, 41, 8, lock=True)


def test_post_always_returns_202_and_schedules_new_task():
    client, _ = _client()
    row = _row()
    claim = SimpleNamespace(
        row=row,
        binding=_binding(),
        should_start=True,
        request_conflict=False,
    )
    schedule = Mock()
    with patch.object(
        crud_results,
        "has_request_record",
        new=AsyncMock(return_value=False),
    ), patch.object(
        submissions,
        "_submitted_registry_inputs",
        new=AsyncMock(return_value=(_submitted(), ("CREATED", "CREATED"), None)),
    ), patch.object(
        submissions,
        "claim_submission",
        new=AsyncMock(return_value=claim),
    ), patch.object(
        submissions,
        "accept_task",
        new=AsyncMock(),
    ), patch.object(
        submissions,
        "schedule_change_orchestration",
        new=schedule,
    ):
        response = client.post("/api/change-results", json=_payload())

    assert response.status_code == 202
    assert response.json()["data"]["phase"] == "PREPARING"
    schedule.assert_called_once_with(41, 7, "owner")


def test_succeeded_result_exposes_persisted_directed_transition_snapshot():
    row = _succeeded()
    row.transition_snapshot = {
        "classification_scheme_version": "land-cover-6/v1",
        "nodata_value": 255,
        "transition_pixel_counts": [0, 1] + [0] * 34,
        "transition_area_m2": [0.0, 100.0] + [0.0] * 34,
        "unchanged_pixel_count": 2,
        "unchanged_area_m2": 200.0,
        "nodata_pixel_count": 1,
        "nodata_area_m2": 100.0,
    }
    assert (
        results.serialize_result(row, REQUEST_ID)["transition"]
        == row.transition_snapshot
    )


def test_retry_legacy_submitted_inputs_requires_new_submission():
    client, _ = _client()
    failed = _row(status="FAILED", phase="FAILED", submitted_inputs=_legacy_submitted())
    with patch.object(
        crud_results, "get_request_submission", new=AsyncMock(return_value=(None, failed)),
    ), patch.object(
        submissions, "claim_submission", new=AsyncMock(),
    ) as claim:
        response = client.post(
            f"/api/change-results/{REQUEST_ID}/retry",
            json={"request_id": RETRY_ID},
        )

    assert response.status_code == 409
    assert response.json()["message"] == "原任务使用的模型版本已不可用。请选择可用的模型后重新检测。"
    assert response.json()["data"]["can_resubmit"] is False
    claim.assert_not_awaited()


def test_retry_requires_two_distinct_frozen_image_records():
    client, _ = _client()
    submitted = _submitted()
    submitted["after_image_id"] = submitted["before_image_id"]
    failed = _row(status="FAILED", phase="FAILED", submitted_inputs=submitted)
    with patch.object(
        crud_results, "get_request_submission", new=AsyncMock(return_value=(None, failed)),
    ):
        response = client.post(f"/api/change-results/{REQUEST_ID}/retry", json={"request_id": RETRY_ID})

    assert response.status_code == 422
    assert response.json()["message"] == "请选择两条不同的影像记录"
    assert response.json()["data"]["can_resubmit"] is False


def test_post_replay_of_completed_request_still_returns_202():
    client, _ = _client()
    binding = _binding(
        change_result_id=41,
        request_fingerprint=submissions._request_fingerprint(
            CreateChangeResultRequest(**_payload())
        ),
    )
    with patch.object(
        crud_results,
        "has_request_record",
        new=AsyncMock(return_value=True),
    ), patch.object(
        crud_results,
        "get_bound_submission",
        new=AsyncMock(return_value=(binding, _succeeded())),
    ):
        response = client.post("/api/change-results", json=_payload())

    assert response.status_code == 202
    assert response.json()["data"]["status"] == "SUCCEEDED"


@pytest.mark.parametrize(("method", "expected_status"), [("GET", 200), ("POST", 202)])
def test_lookup_and_replay_use_the_sources_from_the_bound_result(monkeypatch, method, expected_status):
    client, _ = _client()
    binding = _binding(
        request_fingerprint=submissions._request_fingerprint(CreateChangeResultRequest(**_payload())),
        before_source="WAITING", after_source="REUSED",
    )
    monkeypatch.setattr(crud_results, "has_request_record", AsyncMock(return_value=True))
    monkeypatch.setattr(crud_results, "get_bound_submission", AsyncMock(return_value=(binding, _succeeded())))

    if method == "GET":
        response = client.get(f"/api/change-results/{REQUEST_ID}")
    else:
        response = client.post("/api/change-results", json=_payload())

    assert response.status_code == expected_status, response.text
    periods = response.json()["data"]["periods"]
    assert [periods[period]["source"] for period in ("before", "after")] == ["WAITING", "REUSED"]


def test_post_replay_of_failed_request_returns_202_with_retry_details():
    client, _ = _client()
    binding = _binding(
        change_result_id=41,
        request_fingerprint=submissions._request_fingerprint(
            CreateChangeResultRequest(**_payload())
        ),
    )
    failed = _row(
        status="FAILED",
        phase="FAILED",
        completed_at=datetime(2026, 9, 10, tzinfo=timezone.utc),
        error_code="IDENTIFICATION_EXECUTION_FAILED",
        error_message="识别执行失败",
        error_data={"retryable": True, "periods": {"after": {"reason": "推理失败"}}},
    )
    with patch.object(
        crud_results,
        "has_request_record",
        new=AsyncMock(return_value=True),
    ), patch.object(
        crud_results,
        "get_bound_submission",
        new=AsyncMock(return_value=(binding, failed)),
    ):
        response = client.post("/api/change-results", json=_payload())

    assert response.status_code == 202
    assert response.json()["data"]["error_code"] == "IDENTIFICATION_EXECUTION_FAILED"
    assert response.json()["data"]["error_data"]["retryable"] is True


@pytest.mark.parametrize("reason_code", ["INVALID_CHANGE_AREA", "unknown /private/image"])
def test_query_confirmed_internal_failure_preserves_task_and_hides_diagnostics(monkeypatch, reason_code):
    client, _ = _client()
    failed = _row(
        status="FAILED", phase="FAILED", error_http_status=500, error_code="CHANGE_RESULT_FAILED",
        error_message="Traceback in /private/worker",
        error_data={"retryable": True, "trace_id": "trace-123", "reason_code": reason_code},
    )
    monkeypatch.setattr(crud_results, "get_request_submission", AsyncMock(return_value=(None, failed)))

    response = client.get(f"/api/change-results/{REQUEST_ID}")

    assert response.status_code == 500
    body = response.json()
    assert body["message"] == "系统出现故障，请联系开发人员"
    assert body["data"]["status"] == "FAILED"
    assert body["data"]["request_id"] == REQUEST_ID
    assert body["data"]["result_id"] == 41
    assert body["data"]["inputs"] == {"before_image_id": 1, "after_image_id": 2, "model_id": 11}
    assert body["data"]["trace_id"] == "trace-123"
    assert body["data"]["actions"] == ["retry"]
    if reason_code == "INVALID_CHANGE_AREA":
        assert body["data"]["reason_code"] == "INVALID_CHANGE_AREA"
    else:
        assert "reason_code" not in body["data"]
    assert "/private/" not in response.text


def test_post_replay_upgrades_matching_legacy_request_fingerprint():
    client, database = _client()
    binding = _binding(
        change_result_id=41,
        request_fingerprint="legacy:0123456789abcdef0123456789abcdef",
    )
    row = _succeeded()
    row.submitted_inputs = _legacy_submitted()
    with patch.object(
        crud_results,
        "has_request_record",
        new=AsyncMock(return_value=True),
    ), patch.object(
        crud_results,
        "get_bound_submission",
        new=AsyncMock(return_value=(binding, row)),
    ):
        response = client.post("/api/change-results", json=_payload())

    assert response.status_code == 202
    assert response.json()["data"]["inputs"]["model_id"] is None
    assert binding.request_fingerprint == submissions._request_fingerprint(
        CreateChangeResultRequest(**_payload())
    )
    assert database.commits == 1


@pytest.mark.parametrize("changed_input", [{"after_image_id": 99}, {"model_id": 99}])
def test_post_rejects_legacy_request_id_for_different_selection(changed_input):
    client, database = _client()
    binding = _binding(
        change_result_id=41,
        request_fingerprint="legacy:0123456789abcdef0123456789abcdef",
    )
    row = _succeeded()
    row.submitted_inputs = _legacy_submitted()
    with patch.object(
        crud_results,
        "has_request_record",
        new=AsyncMock(return_value=True),
    ), patch.object(
        crud_results,
        "get_bound_submission",
        new=AsyncMock(return_value=(binding, row)),
    ):
        response = client.post("/api/change-results", json=_payload() | changed_input)

    assert response.status_code == 409
    assert response.json()["data"]["error_code"] == "REQUEST_ID_CONFLICT"
    assert binding.request_fingerprint.startswith("legacy:")
    assert database.commits == 0


def test_post_rejects_same_request_id_for_different_selection():
    client, _ = _client()
    binding = _binding(
        change_result_id=41,
        request_fingerprint="f" * 64,
    )
    with patch.object(
        crud_results,
        "has_request_record",
        new=AsyncMock(return_value=True),
    ), patch.object(
        crud_results, "get_bound_submission", new=AsyncMock(return_value=(binding, _row())),
    ):
        response = client.post("/api/change-results", json=_payload())

    assert response.status_code == 409
    assert response.json()["data"]["error_code"] == "REQUEST_ID_CONFLICT"


def test_get_processing_includes_selection_and_period_progress():
    client, _ = _client()
    row = _row(
        phase="ENSURING_AFTER",
        submitted_inputs=_legacy_submitted(),
        before_result_id="before-result",
        before_identity_sha256="a" * 64,
    )
    with patch.object(
        crud_results,
        "get_request_submission",
        new=AsyncMock(return_value=(None, row)),
    ):
        response = client.get(f"/api/change-results/{REQUEST_ID}")

    assert response.status_code == 202
    data = response.json()["data"]
    assert data["inputs"] == {
        "before_image_id": 1,
        "after_image_id": 2,
        "model_id": None,
    }
    assert data["periods"]["before"]["status"] == "SUCCEEDED"
    assert data["periods"]["after"]["status"] == "PROCESSING"


def test_get_registry_job_without_stage_uses_only_confirmed_progress(monkeypatch):
    client, _ = _client()
    row = _row(phase="ENSURING_BEFORE")
    monkeypatch.setattr(crud_results, "get_request_submission", AsyncMock(return_value=(None, row)))
    monkeypatch.setattr(results.crud_jobs, "get_classification_progress", AsyncMock(return_value={
        "before-result": results.crud_jobs.ClassificationProgress("PROCESSING", "RUNNING", None, None),
        "after-result": results.crud_jobs.ClassificationProgress("PROCESSING", "QUEUED", None, None),
    }))

    response = client.get(f"/api/change-results/{REQUEST_ID}")

    assert response.status_code == 202
    assert response.json()["data"]["periods"] == {
        "before": {"status": "PROCESSING", "task_status": "RUNNING"},
        "after": {"status": "PENDING", "task_status": "QUEUED", "wait_reason": "QUEUED"},
    }


def test_stale_processing_query_preserves_progress_and_retry_does_not_start(monkeypatch):
    client, database = _client()
    last_update = datetime.now(timezone.utc) - timedelta(minutes=3)
    row = _row(heartbeat_at=last_update, phase="ENSURING_AFTER", before_result_id="before-result")
    monkeypatch.setattr(crud_results, "get_request_submission", AsyncMock(return_value=(None, row)))
    monkeypatch.setattr(results.crud_jobs, "get_classification_progress", AsyncMock(return_value={
        "after-result": results.crud_jobs.ClassificationProgress("PROCESSING", "QUEUED", None, None),
    }))

    checked = client.get(f"/api/change-results/{REQUEST_ID}")
    retried = client.post(f"/api/change-results/{REQUEST_ID}/retry", json={"request_id": RETRY_ID})

    assert checked.status_code == 202, checked.text
    progress = checked.json()["data"]
    assert progress["checking"] is True
    assert progress["heartbeat_at"] == last_update.isoformat()
    assert progress["periods"]["before"]["status"] == "SUCCEEDED"
    assert progress["periods"]["after"] == {"status": "PENDING", "task_status": "QUEUED", "wait_reason": "QUEUED"}
    assert retried.status_code == 409, retried.text
    assert retried.json()["data"]["error_code"] == "CHANGE_RESULT_NOT_RETRYABLE"
    assert database.commits == 0


def test_get_other_users_request_returns_404():
    client, _ = _client(user_id=8)
    with patch.object(
        crud_results,
        "get_request_submission",
        new=AsyncMock(return_value=(None, None)),
    ):
        response = client.get(f"/api/change-results/{REQUEST_ID}")

    assert response.status_code == 404


def test_current_comparison_displays_saved_matrix_while_mapping_runs(monkeypatch):
    client, db = _client()
    row = _succeeded()
    row.status = "PROCESSING"
    row.phase = "GENERATING_ARTIFACTS"
    row.mapping_status = "RUNNING"
    row.completed_at = None
    row.heartbeat_at = datetime.now(timezone.utc)
    monkeypatch.setattr(crud_results, "get_request_submission", AsyncMock(return_value=(None, row)))

    response = client.get(f"/api/change-results/{REQUEST_ID}")

    assert response.status_code == 202, response.text
    data = response.json()["data"]
    assert data["matrix_status"] == "READY"
    assert data["mapping_status"] == "RUNNING"
    assert data["matrix_m2"] == row.matrix_m2
    assert data["calculated_at"] == row.calculated_at.isoformat()
    assert data["artifacts"] is None
    assert db.commits == 0


def test_history_lists_complete_and_legacy_results_without_writing():
    client, db = _client()
    complete = _succeeded()
    legacy = _succeeded()
    legacy.id = 40
    legacy.calculated_at = None
    legacy.submitted_inputs = _legacy_submitted()

    with patch.object(
        crud_results,
        "list_history",
        new=AsyncMock(return_value=([complete, legacy], 2)),
        create=True,
    ):
        response = client.get("/api/change-results/history")

    assert response.status_code == 200
    assert response.json()["data"] == {
        "items": [
            {
                "result_id": 41,
                "request_id": REQUEST_ID,
                "completed_at": "2026-09-10T00:00:00+00:00",
                "calculated_at": "2026-09-10T00:00:00+00:00",
                "matrix_status": "READY",
                "mapping_status": "UNVERIFIED",
                "result_status": "AVAILABLE",
                "model_available": True,
                "model": {"id": 11, "name": "分类模型", "version": "1.0.0", "version_id": 31, "status": "CURRENT"},
                "before": complete.before_snapshot,
                "after": complete.after_snapshot,
            },
            {
                "result_id": 40,
                "request_id": REQUEST_ID,
                "completed_at": "2026-09-10T00:00:00+00:00",
                "calculated_at": None,
                "matrix_status": "NOT_READY",
                "mapping_status": "UNVERIFIED",
                "result_status": "INCOMPLETE",
                "model_available": False,
                "model": {"id": None, "name": None, "version": None, "version_id": None, "status": "LEGACY_UNVERIFIED"},
                "before": legacy.before_snapshot,
                "after": legacy.after_snapshot,
            },
        ],
        "total": 2,
        "page": 1,
        "page_size": 20,
    }
    assert db.commits == 0


def test_history_detail_rejects_incomplete_legacy_result_before_serializing():
    client, db = _client()
    legacy = _succeeded()
    legacy.calculated_at = None
    legacy.submitted_inputs = _legacy_submitted()

    with patch.object(
        crud_results,
        "get_history_by_id",
        new=AsyncMock(return_value=legacy),
        create=True,
    ):
        response = client.get("/api/change-results/history/41")

    assert response.status_code == 409
    assert response.json()["data"] == {"result_id": 41, "status": "INCOMPLETE"}
    assert db.commits == 0


@pytest.mark.parametrize("model_available", [True, False])
def test_history_detail_returns_optional_grid_without_writing(model_available):
    client, db = _client()
    row = _succeeded()
    if not model_available:
        row.submitted_inputs = _legacy_submitted()

    with patch.object(
        crud_results,
        "get_history_by_id",
        new=AsyncMock(return_value=row),
        create=True,
    ):
        response = client.get("/api/change-results/history/41")

    assert response.status_code == 200
    assert response.json()["data"]["result_id"] == 41
    assert response.json()["data"]["model_available"] is model_available
    assert response.json()["data"]["matrix_m2"] == row.matrix_m2
    assert response.json()["data"]["before"] == row.before_snapshot
    assert response.json()["data"]["after"] == row.after_snapshot
    assert response.json()["data"]["grid"]["crs"] == "EPSG:4528"
    assert response.json()["data"]["analysis"]["resolution"] is None
    assert db.commits == 0


def test_change_history_keeps_saved_horizontal_and_vertical_resolution(monkeypatch):
    client, _ = _client()
    row = _succeeded()
    row.before_snapshot["source"] = {"image": {"id": 1, "resolution": "0.8000"}}
    row.after_snapshot["source"] = {"image": {"id": 2, "raster_resolution": [1.0, 1.0]}}
    monkeypatch.setattr(crud_results, "get_history_by_id", AsyncMock(return_value=row))

    response = client.get(f"/api/change-results/history/{row.id}")

    assert response.status_code == 200
    data = response.json()["data"]
    before = data["before"]["source"]["image"]
    after = data["after"]["source"]["image"]
    assert (before["resolution"], before["resolution_x"], before["resolution_y"]) == ("0.8000", "0.8000", "0.8000")
    assert (after["resolution"], after["resolution_x"], after["resolution_y"]) == (None, None, None)
    assert after["raster_resolution"] == [1.0, 1.0]


def test_history_hides_old_area_diagnostic_without_losing_saved_comparison(monkeypatch):
    client, _ = _client()
    row = _succeeded()
    row.before_snapshot.update(area_status="FAILED", area_failure_detail="Traceback in /private/area")
    monkeypatch.setattr(crud_results, "get_history_by_id", AsyncMock(return_value=row))

    response = client.get("/api/change-results/history/41")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["status"] == "SUCCEEDED"
    assert data["before"]["area_status"] == "FAILED"
    assert data["before"]["area_failure_detail"] == "分类图已保存，面积统计失败。无需重新识别，请联系开发人员"
    assert "/private/" not in response.text


def test_history_keeps_legacy_model_name_without_exposing_a_selectable_model_id(monkeypatch):
    client, _ = _client()
    row = _succeeded()
    row.submitted_inputs = _legacy_submitted()
    row.before_snapshot.update(
        source_model_id=11,
        source={"image": {"id": 1, "name": "历史影像"}, "model": {"id": 11, "name": "旧个人模型"}},
    )
    monkeypatch.setattr(crud_results, "get_history_by_id", AsyncMock(return_value=row))

    response = client.get("/api/change-results/history/41")

    assert response.status_code == 200
    data = response.json()["data"]
    assert data["inputs"]["model_id"] is None
    assert data["before"]["source_model_id"] is None
    assert data["before"]["source"]["model"]["name"] == "旧个人模型"
    assert data["model"]["name"] == "旧个人模型" and data["model"]["status"] == "LEGACY_UNVERIFIED"
    assert row.before_snapshot["source_model_id"] == 11


def test_preparation_key_ignores_snapshot_metadata_and_keeps_json_scalars_stable():
    base = _submitted()
    with_metadata = dict(base)
    with_metadata["snapshot_metadata"] = {
        "before": {
            "name": "影像",
            "capture_date": date(2024, 5, 1).isoformat(),
            "satellite": "Sentinel-2",
            "resolution": format(Decimal("10.0000"), "f"),
        }
    }

    assert submissions._preparation_key(7, base) == submissions._preparation_key(7, with_metadata)

@pytest.mark.parametrize('unit', ['m2', 'ha', 'km2'])
def test_report_route_passes_unit_and_returns_pdf(unit):
    client, _ = _client()
    with patch.object(
        report,
        'build_change_report',
        new=AsyncMock(return_value=b'%PDF-1.4'),
    ) as build_report:
        response = client.get(f'/api/change-results/history/41/report.pdf?unit={unit}')

    assert response.status_code == 200
    assert response.headers['content-type'].startswith('application/pdf')
    assert response.headers['cache-control'] == 'no-store'
    build_report.assert_awaited_once_with(ANY, 41, 7, unit, task_id=None)


def test_report_route_defaults_to_hectares():
    client, _ = _client()
    with patch.object(
        report,
        'build_change_report',
        new=AsyncMock(return_value=b'%PDF-1.4'),
    ) as build_report:
        response = client.get('/api/change-results/history/41/report.pdf')

    assert response.status_code == 200
    assert build_report.await_args.args[-1] == 'ha'


@pytest.mark.parametrize(
    ("availability", "status", "message"),
    [
        ("missing", 404, "历史记录不存在或无权访问"),
        ("incomplete", 409, "历史结果数据不完整，无法生成报告。请联系开发人员"),
        ("available", 422, "请选择平方米、公顷或平方千米作为面积单位"),
    ],
)
def test_report_validates_the_unit_after_the_history_record(availability, status, message):
    client, _ = _client()
    row = None if availability == "missing" else _succeeded()
    if availability == "incomplete":
        row.calculated_at = None
    with patch.object(
        crud_results,
        "get_history_by_id",
        new=AsyncMock(return_value=row),
    ), patch.object(
        report.legacy_pdf,
        "get_user_by_id",
        new=AsyncMock(return_value=SimpleNamespace(id=7)),
    ):
        response = client.get('/api/change-results/history/41/report.pdf?unit=acre')

    assert response.status_code == status
    payload = response.json()
    assert payload['message'] == message
    assert payload['data']['missing_items'] == []
