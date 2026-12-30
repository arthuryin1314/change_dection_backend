import errno
import logging
from pathlib import Path

import fiona
import pytest

from services.exports import artifacts, lifecycle
from tests.identification.test_identification_results_postgres_integration import _seed_legacy_result
from tests.support.vector_exports import VECTOR_URL, vector_request
from utils.content_hash import FileIdentity


pytestmark = pytest.mark.postgres


def _submit(env):
    result_id = _seed_legacy_result(env, status="SUCCEEDED")
    response = env.client.post(VECTOR_URL, json=vector_request("identification", result_id))
    assert response.status_code == 202, response.text
    item = response.json()["data"]
    assert item["status"] == "queued"
    return result_id, item["id"]


def _status(env, export_id):
    response = env.client.get(f"/api/exports/{export_id}")
    assert response.status_code == 200, response.text
    return response.json()["data"]["status"]


def _restart(env):
    worker = lifecycle.VectorExportLifecycle(env.sessions)
    env.client.portal.call(worker.recover)
    return worker


@pytest.mark.parametrize("interrupted", [False, True], ids=["waiting-to-be-claimed", "partial-write"])
def test_restart_continues_an_unfinished_export(inference_env, interrupted):
    env = inference_env
    _, export_id = _submit(env)
    product = artifacts.product(export_id, "gpkg")
    if interrupted:
        with env.connection.cursor() as cursor:
            cursor.execute("UPDATE vector_exports SET status='running' WHERE id=%s", (export_id,))
        partial = product.parent / ".staging-interrupted" / "identification.gpkg"
        partial.parent.mkdir(parents=True)
        partial.write_bytes(b"partial geopackage")

    assert env.client.post(f"/api/exports/{export_id}/download").status_code == 409
    restarted = _restart(env)
    assert _status(env, export_id) == "queued"
    assert env.client.portal.call(restarted.process_next)
    assert _status(env, export_id) == "ready"
    assert list(product.parent.iterdir()) == [product]
    with fiona.open(product) as layer:
        assert len(layer) == 1
        assert layer.crs.to_epsg() == 4326


def test_restart_keeps_the_complete_product_and_removes_residual_staging(inference_env, monkeypatch):
    env = inference_env
    _, export_id = _submit(env)
    product = artifacts.product(export_id, "gpkg")

    async def interrupted_commit(db, export, now):
        assert export.status == "ready"
        raise RuntimeError("interruption after product publication")

    with monkeypatch.context() as change:
        change.setattr(lifecycle, "record_export_outcome", interrupted_commit)
        with pytest.raises(RuntimeError, match="interruption after product publication"):
            env.client.portal.call(env.client.app.state.vector_exports.process_next)

    assert _status(env, export_id) == "running"
    original_identity = FileIdentity.from_path(product)
    original_bytes = product.read_bytes()
    residual = product.parent / ".staging-shutdown"
    residual.mkdir()
    (residual / "partial.tmp").write_bytes(b"left behind")

    restarted = _restart(env)
    assert env.client.portal.call(restarted.process_next)
    assert _status(env, export_id) == "ready"
    assert FileIdentity.from_path(product) == original_identity
    assert product.read_bytes() == original_bytes
    assert list(product.parent.iterdir()) == [product]


def test_failed_disk_publication_has_no_download_and_is_cleaned(inference_env, monkeypatch, caplog):
    env = inference_env
    _, export_id = _submit(env)
    product = artifacts.product(export_id, "gpkg")
    replace = artifacts.os.replace

    def fail_publication(source, destination):
        if destination == product:
            raise OSError(errno.ENOSPC, "simulated export volume full")
        return replace(source, destination)

    with monkeypatch.context() as change:
        change.setattr(artifacts.os, "replace", fail_publication)
        assert env.client.portal.call(env.client.app.state.vector_exports.process_next)

    assert _status(env, export_id) == "failed"
    denied = env.client.post(f"/api/exports/{export_id}/download")
    assert denied.status_code == 409
    assert "simulated" not in denied.text
    assert not product.exists()
    assert not list(product.parent.glob(".staging-*"))
    assert f"矢量导出失败 export_id={export_id}" in caplog.messages

    remove = artifacts.remove

    def refuse_cleanup(target):
        if target == export_id:
            raise PermissionError(errno.EACCES, "simulated sharing violation", str(product.parent))
        remove(target)

    with monkeypatch.context() as change:
        change.setattr(artifacts, "remove", refuse_cleanup)
        env.client.portal.call(env.client.app.state.vector_exports.cleanup_once)
    assert f"清理矢量导出文件失败 export_id={export_id} errno={errno.EACCES}" in caplog.messages
    assert str(product.parent) not in caplog.text
    assert product.parent.exists()
    with caplog.at_level(logging.INFO, logger=lifecycle.logger.name):
        env.client.portal.call(env.client.app.state.vector_exports.cleanup_once)
    assert not product.parent.exists()
    assert f"矢量导出文件已清理 export_id={export_id}" in caplog.messages
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT cleaned_at IS NOT NULL FROM vector_exports WHERE id=%s", (export_id,))
        assert cursor.fetchone() == (True,)


def test_existing_product_stays_downloadable_when_the_calculation_directory_is_replaced(inference_env):
    env = inference_env
    result_id, export_id = _submit(env)
    assert env.client.portal.call(env.client.app.state.vector_exports.process_next)
    assert _status(env, export_id) == "ready"
    product = artifacts.product(export_id, "gpkg")
    original_bytes = product.read_bytes()
    with env.connection.cursor() as cursor:
        cursor.execute("SELECT classes_path FROM classification_results WHERE id=%s", (result_id,))
        source = Path(cursor.fetchone()[0]).parent
    source.rename(source.with_suffix(".old"))
    source.mkdir()

    grant = env.client.post(f"/api/exports/{export_id}/download")
    assert grant.status_code == 200, grant.text
    downloaded = env.client.get(grant.json()["data"]["url"])
    assert downloaded.status_code == 200, downloaded.text
    assert downloaded.content == original_bytes
    reused = env.client.post(VECTOR_URL, json=vector_request("identification", result_id))
    assert reused.status_code == 200, reused.text
    assert reused.json()["data"]["id"] == export_id
