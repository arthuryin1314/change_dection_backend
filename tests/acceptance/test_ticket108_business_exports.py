"""Reconcile routine exports and repair against a saved result and its old messages."""

import asyncio
from uuid import uuid4

from services.exports import pdf_artifacts
from tests.acceptance.ticket108_business_evidence import INBOX, data, inbox, print_entry
from tests.support.binary_change import BinaryContainers, TASKS, consumer, pair, register_binary, submit
from tests.support.comparison_workflow import (
    comparison_env as comparison_fixture,
    submit_and_complete_comparison,
    wait_for_comparison_response,
)
from tests.support.postgres import POSTGRES_MARKS
from tests.support.vector_exports import VECTOR_URL, vector_request


pytestmark = POSTGRES_MARKS
comparison_env = comparison_fixture
PDF_URL = "/api/exports/pdf"
ZIP_URL = "/api/exports/change-zip"


def open_message(env, message):
    opened = data(env.client.post(f"{INBOX}/{message['id']}/open"))
    assert opened["item"]["outcome"] == message["outcome"]
    assert opened["item"]["reason"] == message["reason"]
    return opened["target"]


def run_export(env, scenario, kind, endpoint, payload, lifecycle, detail_endpoint):
    client = env.client
    before = inbox(env)
    accepted = data(client.post(endpoint, json=payload), 202)
    replayed = data(client.post(endpoint, json=payload), 200)
    assert replayed["id"] == accepted["id"]
    assert inbox(env) == before
    assert client.portal.call(lifecycle.process_next)
    detail = f"{detail_endpoint}/{accepted['id']}"
    ready = data(client.get(detail))
    assert ready["status"] == "ready" and ready["size_bytes"] > 0
    after = inbox(env)
    success = after[0][0]
    assert success["outcome"] == "success"
    target = open_message(env, success)
    assert target["status"] == "available"
    task = data(client.get(f"/api/tasks/{target['task_id']}"))
    assert task["status"] == "SUCCEEDED"
    item_key = {"vector_export": "export_item", "pdf_report": "report_item", "change_zip": "zip_item"}[kind]
    assert task[item_key]["id"] == ready["id"]
    print_entry(env, scenario, kind, accepted["id"], None, before, after, 1,
                target=target, state=ready["status"], source_id=payload["result_id"], merged_id=replayed["id"])
    before_download = inbox(env)
    grant = data(client.post(f"{detail}/download"))
    downloaded = client.get(grant["url"])
    assert downloaded.status_code == 200 and len(downloaded.content) == ready["size_bytes"]
    print_entry(env, f"{scenario}-download", kind, accepted["id"], None, before_download, inbox(env), 0,
                downloaded_bytes=len(downloaded.content))
    return ready, success


def test_comparison_exports_each_generate_one_message_and_history_deletion_adds_none(comparison_env):
    env, client = comparison_env, comparison_env.client
    before_comparison = inbox(env)
    comparison, result_id = submit_and_complete_comparison(env)
    after_comparison = inbox(env)
    (success,), _ = after_comparison
    assert success["outcome"] == "success"
    target = open_message(env, success)
    completed = data(client.get(f"/api/change-results/{comparison['request_id']}"))
    assert completed["mapping_status"] == "SUCCEEDED"
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT count(*) FROM inference_jobs WHERE status='SUCCEEDED'")
        (jobs,) = cursor.fetchone()
    assert jobs == 2
    print_entry(env, "comparison-two-periods-and-map", "classification_change", result_id, comparison["request_id"],
                before_comparison, after_comparison, 1, target=target, state="SUCCEEDED", successful_period_jobs=jobs)

    first, old_zip = run_export(env, "zip", "change_zip", ZIP_URL, {"result_id": str(result_id)}, client.app.state.change_zip,
                                ZIP_URL)
    assert data(client.post(ZIP_URL, json={"result_id": str(result_id)}))["id"] == first["id"]
    before_expiry = inbox(env)
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE change_zip_exports SET expires_at=now() WHERE id=%s", (first["id"],))
    expired_target = open_message(env, old_zip)
    expired = data(client.get(f"/api/tasks/{expired_target['task_id']}"))["zip_item"]
    assert expired["status"] == "expired" and expired["id"] == first["id"]
    assert client.post(f"{ZIP_URL}/{first['id']}/download").status_code == 410
    assert not client.portal.call(client.app.state.change_zip.process_next)
    print_entry(env, "zip-expired", "change_zip", first["id"], None, before_expiry, inbox(env), 0,
                state=expired["status"], old_message_target=expired_target)
    repacked, _ = run_export(env, "zip-repack", "change_zip", ZIP_URL, {"result_id": str(result_id)},
                             client.app.state.change_zip, ZIP_URL)
    assert repacked["id"] != first["id"]
    assert open_message(env, old_zip) == expired_target

    report = {"source": "classification_change", "result_id": str(result_id), "unit": "ha"}
    report_worker = client.app.state.pdf_reports
    original, _ = run_export(env, "report", "pdf_report", PDF_URL, report, report_worker, PDF_URL)
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE images SET image_name='更新后的影像名称' WHERE id=%s", (comparison["before_image_id"],))
    current = data(client.get(f"{PDF_URL}/{original['id']}"))
    update = {**report, "operation": "update", "base_export_id": original["id"],
              "materials_revision": current["materials_revision"]}
    updated, _ = run_export(env, "report-update", "pdf_report", PDF_URL, update, report_worker, PDF_URL)
    assert updated["id"] != original["id"]
    pdf_artifacts.product(original["id"]).unlink()
    rebuild = {**report, "operation": "rebuild", "base_export_id": original["id"]}
    rebuilt, _ = run_export(env, "report-rebuild", "pdf_report", PDF_URL, rebuild, report_worker, PDF_URL)
    assert rebuilt["id"] not in (original["id"], updated["id"])

    for file_format in ("gpkg", "shp"):
        payload = vector_request("classification_change", result_id, file_format)
        run_export(env, f"comparison-vector-{file_format}", "vector_export", VECTOR_URL, payload,
                   client.app.state.vector_exports, "/api/exports")

    history = "/api/change-results/history"
    before_deletion = inbox(env)
    preview = data(client.post(f"{history}/delete-preview", json={"result_ids": [result_id]}))
    confirmation = {"confirmation_token": preview["confirmation_token"]}
    assert data(client.post(f"{history}/delete-confirm", json=confirmation))["deleted_ids"] == [result_id]
    assert client.post(f"{history}/delete-confirm", json=confirmation).status_code == 409
    for message in before_deletion[0]:
        assert open_message(env, message)["status"] == "deleted"
    print_entry(env, "comparison-history-deleted", "classification_change", result_id, comparison["request_id"],
                before_deletion, inbox(env), 0, deleted_message_ids=[message["id"] for message in before_deletion[0]])


def test_failed_mapping_keeps_one_old_partial_message_after_a_successful_regeneration(comparison_env, monkeypatch):
    from services.change import mapping_execution

    env, client = comparison_env, comparison_env.client

    def fail_mapping(*_args, **_kwargs):
        raise OSError("controlled mapping write failure")

    before = inbox(env)
    with monkeypatch.context() as fault:
        fault.setattr(mapping_execution, "_prepare", fail_mapping)
        comparison, result_id = submit_and_complete_comparison(env)
    original = wait_for_comparison_response(env, comparison["request_id"])
    assert original["matrix_status"] == "READY" and original["mapping_status"] == "FAILED"
    after_failure = inbox(env)
    (old,), _ = after_failure
    assert old["outcome"] == "partial"
    regeneration = {"request_id": str(uuid4()), "expected_mapping_attempt_id": original["mapping_attempt_id"]}
    path = f"/api/change-results/history/{result_id}/mapping/regenerate"
    accepted = data(client.post(path, json=regeneration), 200, 202)
    assert accepted["mapping_request_disposition"] == "ACCEPTED"
    saved = wait_for_comparison_response(env, comparison["request_id"])
    assert saved["mapping_status"] == "SUCCEEDED" and saved["matrix_m2"] == original["matrix_m2"]
    final = inbox(env)
    (success, original_notice), _ = final
    assert (success["operation_type"], success["outcome"]) == ("change_mapping", "success")
    assert original_notice == old
    old_target = open_message(env, old)
    assert data(client.get(f"/api/tasks/{old_target['task_id']}"))["status"] == "SUCCEEDED"
    new_target = open_message(env, success)
    assert new_target == {"status": "available", "change_result_id": result_id}
    print_entry(env, "comparison-map-failed", "classification_change", result_id, comparison["request_id"], before,
                after_failure, 1, target=old_target, state="PARTIAL", current_mapping_state="SUCCEEDED")
    print_entry(env, "comparison-map-regenerated", "change_mapping", result_id, regeneration["request_id"], after_failure,
                final, 1, target=new_target, state="SUCCEEDED")
    before_replay = inbox(env)
    replayed = data(client.post(path, json=regeneration), 200, 202)
    assert replayed["mapping_request_disposition"] == "REPLAYED"
    assert replayed["mapping_request_attempt_id"] == accepted["mapping_request_attempt_id"]
    print_entry(env, "comparison-map-replayed", "change_mapping", result_id, regeneration["request_id"], before_replay,
                inbox(env), 0, state=replayed["mapping_status"])


def test_binary_repair_replay_keeps_one_message_and_deletion_keeps_its_outcome(inference_env):
    env, client = inference_env, inference_env.client
    request = str(uuid4())
    accepted = submit(env, {**pair(env), "model_id": register_binary(env)["model_id"], "request_id": request})
    assert asyncio.run(consumer(env, BinaryContainers()).run_once())
    result_id = accepted["task_id"]
    raster = env.binary_root / result_id / "binary.tif"
    original = raster.read_bytes()
    raster.unlink()

    before = inbox(env)
    endpoint = f"{TASKS}/{result_id}/result/repairs"
    payload = {"request_id": str(uuid4())}
    repair = data(client.post(endpoint, json=payload), 202)
    assert data(client.post(endpoint, json=payload), 202)["id"] == repair["id"]
    assert inbox(env) == before
    assert asyncio.run(consumer(env, BinaryContainers()).run_once())
    receipt = f"{endpoint}/requests/{payload['request_id']}"
    assert data(client.get(receipt))["status"] == "SUCCEEDED"
    assert raster.read_bytes() == original
    after = inbox(env)
    success = after[0][0]
    assert success["outcome"] == "success"
    target = open_message(env, success)
    assert target == {"status": "available", "task_id": repair["personal_task_id"]}
    print_entry(env, "binary-repair", "binary_repair", repair["id"], payload["request_id"], before, after, 1,
                target=target, state="SUCCEEDED", source_id=result_id)

    history = "/api/change-results/history"
    before_delete = inbox(env)
    preview = data(client.post(f"{history}/delete-preview", json={"result_ids": [f"binary:{result_id}"]}))
    deleted = data(client.post(f"{history}/delete-confirm", json={"confirmation_token": preview["confirmation_token"]}))
    assert deleted["deleted_ids"] == [f"binary:{result_id}"]
    replay = client.post(endpoint, json=payload)
    assert replay.status_code == 410
    old_target = open_message(env, success)
    assert old_target["status"] == "deleted"
    print_entry(env, "binary-repair-source-deleted", "binary_repair", repair["id"], payload["request_id"],
                before_delete, inbox(env), 0, old_message_target=old_target, replay_status=replay.status_code)
