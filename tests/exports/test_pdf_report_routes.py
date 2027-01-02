from fastapi.testclient import TestClient
import pytest

from tests.support.comparison_workflow import (
    comparison_env as comparison_fixture,
    submit_and_complete_comparison as _complete_comparison,
)


PDF_URL = "/api/exports/pdf"
REQUEST = {"source": "binary_change", "result_id": "6ca0dce3d0c34566b82cce76d5b3ec7c", "unit": "ha"}
comparison_env = comparison_fixture


def test_pdf_export_endpoints_require_owner_authentication():
    from main import app

    client = TestClient(app)
    assert client.post(PDF_URL, json=REQUEST).status_code == 401
    assert client.get(PDF_URL, params=REQUEST).status_code == 401
    assert client.get(f"{PDF_URL}/versions", params=REQUEST).status_code == 401
    assert client.get(f"{PDF_URL}/1").status_code == 401
    assert client.get(f"{PDF_URL}/1/preview").status_code == 401
    assert client.post(f"{PDF_URL}/1/download").status_code == 401
    assert client.get(f"{PDF_URL}/1/download/file/claim").status_code == 401


@pytest.mark.parametrize("path", [
    "/api/change-results/history/0/report.pdf",
    "/api/change-results/history/-1/report.pdf",
    "/api/change-results/history/9223372036854775808/report.pdf",
    "/api/binary-change-tasks/bad-id/result/report.pdf",
    f"/api/binary-change-tasks/{'0' * 33}/result/report.pdf",
])
def test_legacy_pdf_routes_reject_invalid_result_ids(monkeypatch, path):
    from types import SimpleNamespace

    from main import app
    from utils.security.get_user_by_token import get_current_user

    monkeypatch.setitem(app.dependency_overrides, get_current_user, lambda: SimpleNamespace(id=1))
    response = TestClient(app).get(path)
    assert response.status_code == 422, response.text
    assert response.json()["code"] == 422


def _report_text(content):
    from io import BytesIO
    from pypdf import PdfReader

    return "\n".join(page.extract_text() for page in PdfReader(BytesIO(content)).pages)


def _seed_binary_history(env):
    import numpy as np
    from rasterio.transform import from_origin

    from tests.binary_change.test_binary_change_tasks import seed_saved_binary_result

    result_id = seed_saved_binary_result(
        env, np.ones((10, 11), dtype=np.uint8), "EPSG:6933", from_origin(100000, 3100000, 100, 100),
    )
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE personal_task_attempts SET status='SUCCEEDED', finished_at=now() WHERE business_id=%s",
                       (result_id,))
    return result_id


def _change_image(env, name, date):
    with env.connection.cursor() as cursor:
        cursor.execute(
            "UPDATE images SET image_name=%s, capture_date=%s WHERE id=%s", (name, date, env.image_id),
        )


def _submit(env, payload, status=202):
    answer = env.client.post(PDF_URL, json=payload)
    assert answer.status_code == status, answer.text
    return answer.json()["data"]


def _report_messages(client):
    response = client.get("/api/notifications")
    assert response.status_code == 200, response.text
    return [item for item in response.json()["data"]["items"] if item["operation_type"] == "pdf_report"]


@pytest.mark.postgres
@pytest.mark.parametrize("source", ["classification_change", "binary_change"])
def test_legacy_report_render_is_visible_and_cannot_deliver_after_history_deletion(comparison_env, monkeypatch, source):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from services.binary_change import report as binary_report
    from services.change import report as comparison_report

    env = comparison_env
    client = env.client
    history = "/api/change-results/history"
    if source == "classification_change":
        _, result_id = _complete_comparison(env)
        report_url = f"{history}/{result_id}/report.pdf"
        report = comparison_report
    else:
        binary_id = _seed_binary_history(env)
        result_id = f"binary:{binary_id}"
        report_url = f"/api/binary-change-tasks/{binary_id}/result/report.pdf"
        report = binary_report

    selected = {"result_ids": [result_id]}
    plan = client.post(f"{history}/delete-preview", json=selected).json()["data"]
    assert plan["pdf_reports_to_stop"] == 0
    entered, release = Event(), Event()

    def held_render(snapshot, progress):
        entered.set()
        assert release.wait(15)
        if source == "binary_change":
            progress(80, "RENDERING_PDF")
        return b"%PDF-1.4"

    monkeypatch.setattr(report, "render_captured_report", held_render)
    with ThreadPoolExecutor(max_workers=1) as pool:
        active = pool.submit(client.get, report_url, params={"unit": "km2"})
        try:
            assert entered.wait(10), active.result(timeout=1).text
            stale = client.post(f"{history}/delete-confirm", json={"confirmation_token": plan["confirmation_token"]})
            assert stale.status_code == 409, stale.text
            fresh = stale.json()["data"]["preview"]
            assert fresh["pdf_reports_to_stop"] == 1
            (impact,) = [item for item in fresh["impacts"] if item["kind"] == "pdf_report"]
            assert (impact["result_id"], impact["action"], impact["unit"]) == (result_id, "stop", "km2")
            confirmed = client.post(f"{history}/delete-confirm", json={"confirmation_token": fresh["confirmation_token"]})
            assert confirmed.status_code == 200, confirmed.text
        finally:
            release.set()
        rejected = active.result(timeout=10)

    assert rejected.status_code == 404, rejected.text
    assert rejected.json()["data"]["error_code"] == "EXPORT_SOURCE_DELETED"
    assert client.get(report_url).status_code == 404
    assert _report_messages(client) == []


@pytest.mark.postgres
@pytest.mark.parametrize("source", ["classification_change", "binary_change"])
def test_legacy_pdf_response_blocks_closure_until_transfer_finishes(comparison_env, monkeypatch, source):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from starlette.responses import Response

    env = comparison_env
    client = env.client
    if source == "classification_change":
        _, result_id = _complete_comparison(env)
        report_url = f"/api/change-results/history/{result_id}/report.pdf"
    else:
        result_id = _seed_binary_history(env)
        report_url = f"/api/binary-change-tasks/{result_id}/result/report.pdf"
    started, resume = Event(), Event()
    send_response = Response.__call__

    async def wait_in_transfer(self, scope, receive, send):
        if scope["path"] != report_url or self.media_type != "application/pdf":
            return await send_response(self, scope, receive, send)

        async def observe(message):
            if message["type"] == "http.response.body":
                started.set()
                assert await asyncio.to_thread(resume.wait, 10)
            await send(message)

        await send_response(self, scope, receive, observe)

    monkeypatch.setattr(Response, "__call__", wait_in_transfer)
    with ThreadPoolExecutor() as threads:
        active = threads.submit(client.get, report_url)
        try:
            assert started.wait(10), active.result(timeout=1).text
            preview = client.get("/api/users/deleteUser")
            assert [(item["kind"], item["count"]) for item in preview.json()["data"]["blockers"]] == [
                ("download_transfer", 1),
            ]
        finally:
            resume.set()
        assert active.result(timeout=10).content.startswith(b"%PDF-")
    assert client.get("/api/users/deleteUser").json()["data"]["blockers"] == []


@pytest.mark.postgres
def test_confirmed_pdf_update_creates_a_second_version_and_preserves_the_original(inference_env):
    from concurrent.futures import ThreadPoolExecutor

    env = inference_env
    client = env.client
    payload = {**REQUEST, "result_id": _seed_binary_history(env)}
    lifecycle = client.app.state.pdf_reports
    _change_image(env, "旧报告影像 ", "2025-02-02")
    original = _submit(env, payload)
    assert client.portal.call(lifecycle.process_next)
    original_path = f"{PDF_URL}/{original['id']}"
    original_content = client.get(f"{original_path}/preview").content
    _change_image(env, "旧报告影像", "2025-02-02")
    unchanged = client.get(original_path).json()["data"]
    assert unchanged["material_changes"] == [] and unchanged["materials_revision"] is None

    _change_image(env, "确认版影像", "2025-03-03")
    detail = client.get(original_path).json()["data"]
    assert detail["generated_at"] and detail["unit"] == "ha"
    assert {change["field"] for change in detail["material_changes"]} == {"name", "capture_date"}
    update = {
        **payload, "operation": "update", "base_export_id": original["id"],
        "materials_revision": detail["materials_revision"],
    }
    with ThreadPoolExecutor(2) as threads:
        responses = list(threads.map(lambda _: client.post(PDF_URL, json=update), range(2)))
    assert sorted(response.status_code for response in responses) == [200, 202], [r.text for r in responses]
    results = [response.json()["data"] for response in responses]
    newer = results[0]
    assert results[1]["id"] == newer["id"] != original["id"]
    assert newer["operation"] == "update" and newer["base_export_id"] == original["id"]
    assert newer["snapshot_revision"] == update["materials_revision"]
    assert _submit(env, payload, 200)["id"] == newer["id"]
    assert client.portal.call(lifecycle.process_next)
    assert client.get(f"{original_path}/preview").content == original_content
    text = _report_text(client.get(f"{PDF_URL}/{newer['id']}/preview").content)
    assert "确认版影像" in text and "2025-03-03" in text and "旧报告影像" not in text
    versions = client.get(f"{PDF_URL}/versions", params=payload)
    assert versions.status_code == 200, versions.text
    assert [version["id"] for version in versions.json()["data"]] == [newer["id"], original["id"]]
    _change_image(env, "旧报告影像", "2025-02-02")
    reverted = client.get(f"{PDF_URL}/{newer['id']}").json()["data"]
    before = _submit(env, {**payload, "operation": "update", "base_export_id": newer["id"],
                           "materials_revision": reverted["materials_revision"]}, 200)
    assert before["id"] == original["id"]
    assert len(_report_messages(client)) == 2


@pytest.mark.postgres
def test_damaged_pdf_rebuild_uses_original_materials_and_leaves_other_versions_available(inference_env):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime
    import os

    from services.exports import pdf_artifacts
    from tests.support.inference import switch_owner

    env = inference_env
    client = env.client
    result_id = _seed_binary_history(env)
    payload = {**REQUEST, "result_id": result_id}
    lifecycle = client.app.state.pdf_reports
    _change_image(env, "需要重建的原名", "2025-02-02")
    original = _submit(env, payload)
    assert client.portal.call(lifecycle.process_next)
    original_path = f"{PDF_URL}/{original['id']}"
    original_detail = client.get(original_path).json()["data"]
    reissue = {**payload, "operation": "rebuild", "base_export_id": original["id"]}
    assert client.post(PDF_URL, json=reissue).status_code == 409

    _change_image(env, "另存的更新名称", "2025-03-03")
    detail = client.get(original_path).json()["data"]
    updated = _submit(env, {**payload, "operation": "update", "base_export_id": original["id"],
                            "materials_revision": detail["materials_revision"]})
    assert client.portal.call(lifecycle.process_next)
    updated_path = f"{PDF_URL}/{updated['id']}"
    updated_content = client.get(f"{updated_path}/preview").content
    source_file = env.binary_root / result_id / "binary.tif"
    aside = source_file.with_suffix(".aside")
    source_file.rename(aside)

    original_product = pdf_artifacts.product(original["id"])
    signature = original_product.stat()
    with original_product.open("r+b") as stream:
        stream.write(b"Broken PDF")
    os.utime(original_product, ns=(signature.st_atime_ns, signature.st_mtime_ns))
    assert client.get(f"{original_path}/preview").status_code == 409
    broken = client.get(original_path).json()["data"]
    assert broken["status"] == "unavailable" and broken["can_rebuild"]
    assert broken["generated_at"] == original_detail["generated_at"]
    blocked = client.post(PDF_URL, json=reissue)
    assert blocked.status_code == 409, blocked.text
    assert blocked.json()["data"]["missing_items"] == [{"resource": "raster"}]
    assert client.get(f"{updated_path}/preview").content == updated_content
    assert client.get(f"/api/binary-change-tasks/{result_id}/result/report.pdf").content == updated_content
    assert len(_report_messages(client)) == 2
    aside.rename(source_file)

    with ThreadPoolExecutor(2) as threads:
        responses = list(threads.map(lambda _: client.post(PDF_URL, json=reissue), range(2)))
    assert sorted(response.status_code for response in responses) == [200, 202], [r.text for r in responses]
    rebuilt = responses[0].json()["data"]
    assert rebuilt["id"] == responses[1].json()["data"]["id"] and rebuilt["operation"] == "rebuild"
    assert rebuilt["base_export_id"] == original["id"] and rebuilt["snapshot_revision"] == original["snapshot_revision"]
    assert client.portal.call(lifecycle.process_next)
    rebuilt_path = f"{PDF_URL}/{rebuilt['id']}"
    final = client.get(rebuilt_path).json()["data"]
    assert datetime.fromisoformat(final["generated_at"]) > datetime.fromisoformat(original_detail["generated_at"])
    content = client.get(f"{rebuilt_path}/preview")
    assert content.status_code == 200, content.text
    text = _report_text(content.content)
    assert "需要重建的原名" in text and "2025-02-02" in text and "另存的更新名称" not in text
    assert "报告生成时间" in text
    assert len(_report_messages(client)) == 3
    assert client.get(f"{original_path}/preview").status_code == 409
    assert client.get(f"{updated_path}/preview").content == updated_content

    switch_owner(env)
    assert client.get(f"{PDF_URL}/versions", params=payload).status_code == 404
    assert client.get(rebuilt_path).status_code == 404
    assert client.post(PDF_URL, json=reissue).status_code == 404


@pytest.mark.postgres
@pytest.mark.parametrize("pending_operation", ["rebuild", "retry", "reexport"])
def test_confirmed_pdf_update_has_its_own_task_during_rebuild(inference_env, pending_operation):
    from services.exports import pdf_artifacts

    env = inference_env
    client = env.client
    result_id = _seed_binary_history(env)
    payload = {**REQUEST, "result_id": result_id}
    lifecycle = client.app.state.pdf_reports
    _change_image(env, "原名称", "2025-01-01")
    original = _submit(env, payload)
    assert client.portal.call(lifecycle.process_next)

    _change_image(env, "新名称", "2025-02-02")
    detail = client.get(f"{PDF_URL}/{original['id']}").json()["data"]
    newer = _submit(env, {**payload, "operation": "update", "base_export_id": original["id"],
                          "materials_revision": detail["materials_revision"]})
    assert client.portal.call(lifecycle.process_next)
    _change_image(env, "原名称", "2025-01-01")

    pdf_artifacts.product(original["id"]).unlink()
    rebuild = {**payload, "operation": "rebuild", "base_export_id": original["id"]}
    rebuilt = _submit(env, rebuild)
    pending = rebuilt
    if pending_operation == "retry":
        raster = env.binary_root / result_id / "binary.tif"
        aside = raster.with_suffix(".aside")
        raster.rename(aside)
        assert client.portal.call(lifecycle.process_next)
        assert client.get(f"{PDF_URL}/{rebuilt['id']}").json()["data"]["status"] == "failed"
        aside.rename(raster)
    if pending_operation == "reexport":
        assert client.portal.call(lifecycle.process_next)
        with env.connection.cursor() as cursor:
            cursor.execute("UPDATE pdf_report_exports SET expires_at=now() WHERE id=%s", (rebuilt["id"],))
    if pending_operation != "rebuild":
        pending = _submit(env, {**payload, "retry_export_id": rebuilt["id"]})
    assert pending["operation"] == pending_operation and pending["status"] == "queued"
    assert _submit(env, rebuild, 200)["id"] == pending["id"]

    reverted = client.get(f"{PDF_URL}/{newer['id']}").json()["data"]
    update = {**payload, "operation": "update", "base_export_id": newer["id"],
              "materials_revision": reverted["materials_revision"]}
    updated = _submit(env, update)
    assert updated["operation"] == "update" and updated["id"] != pending["id"]
    assert updated["snapshot_revision"] == pending["snapshot_revision"]
    assert _submit(env, update, 200)["id"] == updated["id"]


@pytest.mark.postgres
def test_update_keeps_confirmed_snapshot_for_retry_and_rejects_a_stale_confirmation(inference_env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from services.binary_change import report as binary_report

    env = inference_env
    client = env.client
    result_id = _seed_binary_history(env)
    payload = {**REQUEST, "result_id": result_id}
    lifecycle = client.app.state.pdf_reports
    _change_image(env, "最初影像", "2025-01-01")
    original = _submit(env, payload)
    assert client.portal.call(lifecycle.process_next)
    path = f"{PDF_URL}/{original['id']}"
    original_content = client.get(f"{path}/preview").content
    _change_image(env, "确认时影像", "2025-02-01")
    revision = client.get(path).json()["data"]["materials_revision"]
    update = {**payload, "operation": "update", "base_export_id": original["id"], "materials_revision": revision}

    verifying, release = Event(), Event()
    real_verify = binary_report.verify_captured_report

    def hold_source_verification(snapshot):
        real_verify(snapshot)
        verifying.set()
        assert release.wait(10)

    with monkeypatch.context() as patch, ThreadPoolExecutor(1) as executor:
        patch.setattr(binary_report, "verify_captured_report", hold_source_verification)
        submission = executor.submit(client.post, PDF_URL, json=update)
        try:
            assert verifying.wait(10)
            _change_image(env, "未确认影像", "2025-03-01")
        finally:
            release.set()
        stale = submission.result(timeout=10)
    assert stale.status_code == 409 and stale.json()["data"]["error_code"] == "REPORT_MATERIALS_CHANGED"
    assert [row["id"] for row in client.get(f"{PDF_URL}/versions", params=payload).json()["data"]] == [original["id"]]
    assert len(_report_messages(client)) == 1

    _change_image(env, "确认时影像", "2025-02-01")
    accepted = _submit(env, update)
    source = env.binary_root / result_id / "binary.tif"
    moved = source.with_suffix(".aside")
    source.rename(moved)
    assert client.portal.call(lifecycle.process_next)
    failed = client.get(f"{PDF_URL}/{accepted['id']}").json()["data"]
    assert failed["status"] == "failed" and failed["snapshot_revision"] == revision
    assert client.get(f"{path}/preview").content == original_content
    legacy = client.get(f"/api/binary-change-tasks/{result_id}/result/report.pdf")
    assert legacy.status_code == 200 and legacy.content == original_content
    assert _submit(env, update, 200)["id"] == failed["id"]
    moved.rename(source)

    _change_image(env, "未确认影像", "2025-03-01")
    retry = {**payload, "retry_export_id": failed["id"]}
    retried = _submit(env, retry)
    assert retried["operation"] == "retry" and retried["base_export_id"] == failed["id"]
    assert retried["snapshot_revision"] == revision
    assert _submit(env, retry, 200)["id"] == retried["id"]
    assert client.portal.call(lifecycle.process_next)
    text = _report_text(client.get(f"{PDF_URL}/{retried['id']}/preview").content)
    assert "确认时影像" in text and "2025-02-01" in text and "未确认影像" not in text
    _change_image(env, "确认时影像", "2025-02-01")
    assert _submit(env, update, 200)["id"] == retried["id"]
    assert sorted(item["outcome"] for item in _report_messages(client)) == ["failed", "success", "success"]


@pytest.mark.postgres
def test_binary_pdf_reuses_snapshot_by_unit_and_can_download_after_source_loss(inference_env):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timedelta, timezone

    from tests.support.inference import switch_owner

    env = inference_env
    client = env.client
    result_id = _seed_binary_history(env)
    _change_image(env, "受理时名称", "2025-02-02")
    payload = {**REQUEST, "result_id": result_id}
    assert client.get(PDF_URL, params=payload).json()["data"] is None
    with ThreadPoolExecutor(2) as threads:
        submissions = list(threads.map(lambda _: client.post(PDF_URL, json=payload), range(2)))
    assert sorted(response.status_code for response in submissions) == [200, 202], [
        response.text for response in submissions
    ]
    initial = [response.json()["data"] for response in submissions]
    first = initial[0]
    assert {row["id"] for row in initial} == {first["id"]}
    assert first["status"] == "queued" and first["progress"] == 0 and not first["material_changes"]
    closure = client.delete("/api/users/deleteUser")
    assert closure.status_code == 409 and "PDF 报告" in closure.json()["message"]
    legacy_url = f"/api/binary-change-tasks/{result_id}/result/report.pdf"
    legacy_waiting = client.get(legacy_url)
    assert legacy_waiting.status_code == 409 and "正在生成" in legacy_waiting.json()["message"]

    _change_image(env, "更改后名称", "2025-03-03")
    waiting = _submit(env, payload, 200)
    assert waiting["id"] == first["id"]
    assert {(change["before"], change["after"]) for change in waiting["material_changes"]} == {
        ("受理时名称", "更改后名称"), ("2025-02-02", "2025-03-03"),
    }
    tasks = client.get("/api/tasks?kind=pdf_report&status=active").json()["data"]
    assert [(task["id"], task["report_item"]["id"], task["status"]) for task in tasks["items"]] == [
        (first["task_id"], first["id"], "QUEUED"),
    ]
    assert _report_messages(client) == []
    meters = _submit(env, {**payload, "unit": "m2"})
    assert meters["id"] != first["id"]
    assert client.portal.call(client.app.state.pdf_reports.process_next)
    assert client.portal.call(client.app.state.pdf_reports.process_next)

    path = f"{PDF_URL}/{first['id']}"
    ready = client.get(path).json()["data"]
    assert ready["status"] == "ready" and ready["phase"] == "READY" and ready["progress"] == 100
    until_expiry = datetime.fromisoformat(ready["expires_at"]) - datetime.now(timezone.utc)
    assert timedelta(hours=23, minutes=59) < until_expiry <= timedelta(hours=24)
    assert _submit(env, payload, 200)["expires_at"] == ready["expires_at"]
    preview = client.get(f"{path}/preview")
    assert preview.status_code == 200, preview.text
    assert preview.headers["content-type"] == "application/pdf"
    text = _report_text(preview.content)
    assert "受理时名称" in text and "2025-02-02" in text and "1.0.0" in text
    assert "更改后名称" not in text
    current_text = _report_text(client.get(f"{PDF_URL}/{meters['id']}/preview").content)
    assert "更改后名称" in current_text and "平方米" in current_text
    notices = _report_messages(client)
    assert len(notices) == 2 and all(notice["outcome"] == "success" for notice in notices)

    (env.binary_root / result_id / "binary.tif").unlink()
    assert client.get(f"{path}/preview").content == preview.content
    legacy = client.get(legacy_url)
    assert legacy.status_code == 200 and legacy.content == preview.content
    grant = client.post(f"{path}/download")
    assert grant.status_code == 200, grant.text
    download = grant.json()["data"]["url"]
    assert client.get(download).content == preview.content
    assert client.get(download).status_code == 401
    assert client.get(f"/api/tasks/{first['task_id']}").json()["data"]["report_item"] == ready

    switch_owner(env)
    assert client.get(f"{path}/preview").status_code == 404
    assert client.post(f"{path}/download").status_code == 404


@pytest.mark.postgres
def test_expired_pdf_requires_explicit_retry_with_original_materials_and_can_be_deleted(inference_env):
    env = inference_env
    client = env.client
    result_id = _seed_binary_history(env)
    _change_image(env, "原影像名称", "2025-01-01")
    payload = {**REQUEST, "result_id": result_id}
    first = _submit(env, payload)
    lifecycle = client.app.state.pdf_reports
    assert client.portal.call(lifecycle.process_next)
    first_url = f"{PDF_URL}/{first['id']}"
    grant = client.post(f"{first_url}/download")
    assert grant.status_code == 200, grant.text
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE pdf_report_exports SET expires_at=now() WHERE id=%s", (first["id"],))
    _change_image(env, "新影像名称", "2025-02-01")
    assert client.get(grant.json()["data"]["url"]).status_code == 409
    expired = _submit(env, payload, 200)
    assert expired["id"] == first["id"] and expired["status"] == "expired"
    legacy_expired = client.get(f"/api/binary-change-tasks/{result_id}/result/report.pdf")
    assert legacy_expired.status_code == 409 and "已超过 24 小时" in legacy_expired.json()["message"]
    client.portal.call(lifecycle.cleanup_once)
    notice = _report_messages(client)[0]
    opened = client.post(f"/api/notifications/{notice['id']}/open").json()["data"]["target"]
    assert opened == {"status": "available", "task_id": first["task_id"]}

    retry_payload = {**payload, "retry_export_id": first["id"]}
    retried = _submit(env, retry_payload)
    assert retried["id"] != first["id"]
    assert _submit(env, retry_payload, 200)["id"] == retried["id"]
    assert client.portal.call(lifecycle.process_next)
    assert client.get(f"{first_url}/preview").status_code == 409
    retry_url = f"{PDF_URL}/{retried['id']}"
    text = _report_text(client.get(f"{retry_url}/preview").content)
    assert "原影像名称" in text and "2025-01-01" in text and "新影像名称" not in text

    delete_url = "/api/change-results/history"
    history = {"result_ids": [f"binary:{result_id}"]}
    initial_deletion = client.post(f"{delete_url}/delete-preview", json=history).json()["data"]
    assert initial_deletion["pdf_reports_to_delete"] == 1 and initial_deletion["pdf_reports_to_stop"] == 0
    pending = _submit(env, {**payload, "unit": "km2"})
    stale = client.post(f"{delete_url}/delete-confirm", json={
        "confirmation_token": initial_deletion["confirmation_token"],
    })
    assert stale.status_code == 409 and stale.json()["data"]["error_code"] == "HISTORY_DELETE_PREVIEW_CHANGED"
    deletion = stale.json()["data"]["preview"]
    assert deletion["pdf_reports_to_delete"] == 1 and deletion["pdf_reports_to_stop"] == 1
    assert {(item["id"], item["unit"], item["operation"], item["action"])
            for item in deletion["impacts"] if item["kind"] == "pdf_report"} == {
        (retried["id"], payload["unit"], "reexport", "delete"),
        (pending["id"], "km2", "initial", "stop"),
    }
    confirmed = client.post(f"{delete_url}/delete-confirm", json={"confirmation_token": deletion["confirmation_token"]})
    assert confirmed.status_code == 200, confirmed.text
    assert client.get(f"{retry_url}/preview").status_code == 404
    assert not client.portal.call(lifecycle.process_next)
    client.portal.call(lifecycle.cleanup_once)

    from services.exports import pdf_artifacts

    assert not pdf_artifacts.product(retried["id"]).exists()
    assert not pdf_artifacts.thumbnail_directory(env.user.id, "binary_change", result_id).exists()
    cancelled, *_ = _report_messages(client)
    assert cancelled["outcome"] == "cancelled"
    opened = client.post(f"/api/notifications/{cancelled['id']}/open").json()["data"]
    assert opened["target"]["status"] == "deleted"
    assert client.get(f"{PDF_URL}/{pending['id']}").json()["data"]["status"] == "unavailable"


@pytest.mark.postgres
def test_recovery_publishes_already_saved_pdf_once_when_sources_are_unavailable(inference_env):
    from sqlalchemy.exc import DBAPIError

    from services.exports.pdf_lifecycle import PdfReportLifecycle

    env = inference_env
    client = env.client
    result_id = _seed_binary_history(env)
    payload = {**REQUEST, "result_id": result_id}
    task = _submit(env, payload)
    with env.connection.cursor() as cursor:
        cursor.execute("""
            CREATE FUNCTION interrupt_report_notification() RETURNS trigger LANGUAGE plpgsql AS $$
            BEGIN
                IF NEW.operation_type = 'pdf_report' THEN
                    RAISE EXCEPTION 'interrupt PDF registration at the DB boundary';
                END IF;
                RETURN NEW;
            END
            $$;
            CREATE TRIGGER interrupt_report_notification BEFORE INSERT ON operation_notifications
            FOR EACH ROW EXECUTE FUNCTION interrupt_report_notification();
        """)
    with pytest.raises(DBAPIError, match="interrupt PDF registration"):
        client.portal.call(client.app.state.pdf_reports.process_next)
    assert client.get(f"{PDF_URL}/{task['id']}").json()["data"]["status"] == "running"
    assert _report_messages(client) == []

    (env.binary_root / result_id / "binary.tif").unlink()
    with env.connection.cursor() as cursor:
        cursor.execute("DROP TRIGGER interrupt_report_notification ON operation_notifications")
    restarted = PdfReportLifecycle(env.sessions)
    client.portal.call(restarted.recover)
    assert client.portal.call(restarted.process_next)
    assert not client.portal.call(restarted.process_next)
    preview = client.get(f"{PDF_URL}/{task['id']}/preview")
    assert preview.status_code == 200, preview.text
    assert "黑白变化图" in _report_text(preview.content)
    assert len(_report_messages(client)) == 1


@pytest.mark.postgres
@pytest.mark.parametrize("first", ["report", "closure"])
@pytest.mark.parametrize("operation", ["initial", "update", "rebuild"])
def test_pdf_admission_and_account_closure_share_the_owner_lock(inference_env, monkeypatch, first, operation):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from sqlalchemy import text

    from crud.accounts.users import get_user_by_id
    from services.accounts.account_closure import close_account
    from services.exports import pdf_artifacts, pdf_requests
    from services.image import storage
    from tests.support.inference import switch_owner, wait_for_blocked_request

    env = inference_env
    client = env.client
    result_id = _seed_binary_history(env)
    payload = {**REQUEST, "result_id": result_id}
    submission = dict(payload)
    owner_id = env.user.id
    monkeypatch.setattr(storage, "IMAGE_DIR", env.root)
    if operation != "initial":
        original = _submit(env, payload)
        assert client.portal.call(client.app.state.pdf_reports.process_next)
        submission.update(operation=operation, base_export_id=original["id"])
        if operation == "update":
            _change_image(env, "注销互斥更新测试", "2025-02-02")
            detail = client.get(f"{PDF_URL}/{original['id']}").json()["data"]
            submission["materials_revision"] = detail["materials_revision"]
        else:
            pdf_artifacts.product(original["id"]).unlink()

    if first == "report":
        ready_to_commit, release = Event(), Event()
        accept_task = pdf_requests.accept_task
        lock_owner = None

        async def hold_report_acceptance(db, **kwargs):
            nonlocal lock_owner
            attempt = await accept_task(db, **kwargs)
            lock_owner = await db.scalar(text("SELECT pg_backend_pid()"))
            ready_to_commit.set()
            assert await asyncio.to_thread(release.wait, 10)
            return attempt

        monkeypatch.setattr(pdf_requests, "accept_task", hold_report_acceptance)
        with ThreadPoolExecutor(max_workers=2) as executor:
            submitted = executor.submit(client.post, PDF_URL, json=submission)
            try:
                assert ready_to_commit.wait(10)
                closing = executor.submit(client.delete, "/api/users/deleteUser")
                wait_for_blocked_request(env, lock_owner, closing)
            finally:
                release.set()
            assert submitted.result(timeout=10).status_code == 202
            blocked = closing.result(timeout=10)
        assert blocked.status_code == 409 and "PDF 报告" in blocked.json()["message"]
        assert client.get(PDF_URL, params=payload).json()["data"]["status"] == "queued"
    else:
        from tests.support.accounts import account_closure_confirmation

        confirmation = account_closure_confirmation(client)["confirmation_token"]

        async def close_while_submit_waits():
            async with env.sessions() as db:
                await get_user_by_id(db, owner_id, lock=True)
                blocker = await db.scalar(text("SELECT pg_backend_pid()"))
                with ThreadPoolExecutor(max_workers=1) as executor:
                    submitted = executor.submit(client.post, PDF_URL, json=submission)
                    try:
                        await asyncio.to_thread(wait_for_blocked_request, env, blocker, submitted)
                        assert (await close_account(db, owner_id, env.user.token_version, confirmation))["id"] == owner_id
                    finally:
                        await db.rollback()
                    return submitted.result(timeout=10)

        rejected = asyncio.run(close_while_submit_waits())
        assert rejected.status_code == 401, rejected.text
        assert not client.portal.call(client.app.state.pdf_reports.process_next)

    switch_owner(env)
    assert client.get(PDF_URL, params=payload).status_code == 404
    assert client.get("/api/tasks?kind=pdf_report").json()["data"]["total"] == 0


@pytest.mark.postgres
def test_pdf_history_deletion_denies_new_access_but_keeps_an_open_download(inference_env, monkeypatch):
    import asyncio
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    from router.exports.responses import LeasedDownload
    from services.exports import pdf_artifacts

    env = inference_env
    client = env.client
    result_id = _seed_binary_history(env)
    task = _submit(env, {**REQUEST, "result_id": result_id})
    lifecycle = client.app.state.pdf_reports
    assert client.portal.call(lifecycle.process_next)
    path = f"{PDF_URL}/{task['id']}"
    product = pdf_artifacts.product(task["id"])
    expected = product.read_bytes()
    first = client.post(f"{path}/download").json()["data"]["url"]
    unused = client.post(f"{path}/download").json()["data"]["url"]
    started, proceed = Event(), Event()
    respond = LeasedDownload.__call__

    async def hold_open_stream(self, scope, receive, send):
        async def wait_before_stream(message):
            if self.export_id == task["id"] and message["type"] == "http.response.start":
                started.set()
                assert await asyncio.to_thread(proceed.wait, 10)
            await send(message)

        return await respond(self, scope, receive, wait_before_stream)

    monkeypatch.setattr(LeasedDownload, "__call__", hold_open_stream)
    with ThreadPoolExecutor(max_workers=1) as executor:
        stream = executor.submit(client.get, first)
        try:
            assert started.wait(10)
            endpoint = "/api/change-results/history"
            preview = client.post(f"{endpoint}/delete-preview", json={"result_ids": [f"binary:{result_id}"]})
            assert preview.status_code == 200, preview.text
            deleted = client.post(f"{endpoint}/delete-confirm", json={
                "confirmation_token": preview.json()["data"]["confirmation_token"],
            })
            assert deleted.status_code == 200, deleted.text
            assert client.get(unused).status_code == 404
            assert client.get(f"{path}/preview").status_code == 404
            client.portal.call(lifecycle.cleanup_once)
            assert product.exists()
        finally:
            proceed.set()
        response = stream.result(timeout=10)
    assert response.status_code == 200 and response.content == expected
    client.portal.call(lifecycle.cleanup_once)
    assert not product.exists()
