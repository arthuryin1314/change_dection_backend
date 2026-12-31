import pytest


def _record_source(env, source):
    from crud.image.records import get_image_by_id
    from services.image.content import capture_content
    from utils.content_hash import resolve_stable_content_sha256

    async def save_source():
        digest, identity = resolve_stable_content_sha256(source)
        async with env.sessions.begin() as db:
            image = await get_image_by_id(db, env.image_id, env.user.id)
            assert image is not None
            image.img_path = str(source)
            for name, value in capture_content(source, digest, identity).fields().items():
                setattr(image, name, value)

    env.client.portal.call(save_source)


def _warm_available_sources(env, root):
    from services.exports.report_thumbnails import ThumbnailPreparation

    worker = ThumbnailPreparation(env.sessions, root=root)
    for _ in range(20):
        if not env.client.portal.call(worker.prepare_once):
            return worker
    pytest.fail("小样本的准备扫描没有回到空闲状态")


@pytest.mark.postgres
def test_prepares_a_verified_original_from_the_saved_image_record(inference_env):
    from services.resource.heavy_tasks import heavy_tasks
    from services.exports.report_thumbnails import ThumbnailPreparation

    env = inference_env
    root = env.root / "thumbnail-cache"
    _record_source(env, env.source)
    worker = ThumbnailPreparation(env.sessions, root=root)

    async def keep_foreground_slot():
        async with heavy_tasks.slot("raster", env.user.id):
            return await worker.prepare_once()

    assert not env.client.portal.call(keep_foreground_slot)
    assert not root.exists()
    assert env.client.portal.call(worker.prepare_once)
    scope = root / str(env.user.id) / "original" / str(env.image_id)
    cache_files = list(scope.glob("*.thumbnail"))
    assert cache_files
    assert all(file.stat().st_size > 32 for file in cache_files)
    markers = {file.name: file.stat().st_mtime_ns for file in scope.iterdir()}
    _warm_available_sources(env, root)
    assert {file.name: file.stat().st_mtime_ns for file in scope.iterdir()} == markers
    reports = env.client.get("/api/tasks?kind=pdf_report").json()["data"]
    assert reports["total"] == 0


@pytest.mark.postgres
def test_submitted_old_original_version_survives_until_its_binary_history_is_deleted(inference_env):
    from shutil import copyfile

    import rasterio

    from tests.exports.test_pdf_report_routes import _seed_binary_history
    from tests.identification.test_identification_results_postgres_integration import _seed_legacy_result
    from utils.report.thumbnail_cache import thumbnail_cleanup_lock

    env = inference_env
    classification_id = _seed_legacy_result(env, status="SUCCEEDED")
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE classification_results SET completed_at=now() - interval '1 day' WHERE id=%s",
                       (classification_id,))
    result_id = _seed_binary_history(env)
    root = env.root / "thumbnail-cache"
    source_scope = root / str(env.user.id)
    original_scope = source_scope / "original" / str(env.image_id)
    binary_scope = source_scope / "binary" / result_id
    classification_scope = source_scope / "classification" / classification_id
    _record_source(env, env.source)
    _warm_available_sources(env, root)
    assert list(classification_scope.glob("*.thumbnail"))
    assert list(binary_scope.glob("*.thumbnail"))
    assert list(original_scope.glob("*.thumbnail"))
    candidates = set(original_scope.glob("*.thumbnail"))
    initial = {file.name for file in candidates}
    assert len(initial) == 1

    replacement = env.root / "replacement.tif"
    copyfile(env.source, replacement)
    with rasterio.open(replacement, "r+") as dataset:
        channel = dataset.read(1)
        channel[0, 0] = 12
        dataset.write(channel, 1)
    _record_source(env, replacement)
    worker = _warm_available_sources(env, root)
    current = {file.name for file in original_scope.glob("*.thumbnail")}
    assert len(current - initial) == 1
    assert initial < current

    env.client.portal.call(worker.cleanup_once)
    assert {file.name for file in original_scope.glob("*.thumbnail")} == current

    endpoint = "/api/change-results/history"
    preview = env.client.post(f"{endpoint}/delete-preview", json={"result_ids": [f"binary:{result_id}"]})
    deleted = env.client.post(f"{endpoint}/delete-confirm", json={
        "confirmation_token": preview.json()["data"]["confirmation_token"],
    })
    assert deleted.status_code == 200, deleted.text
    with thumbnail_cleanup_lock(binary_scope) as acquired:
        assert acquired
        env.client.portal.call(worker.cleanup_once)
        assert binary_scope.is_dir()
    env.client.portal.call(worker.cleanup_once)
    assert not binary_scope.exists()
    assert classification_scope.is_dir()
    assert {file.name for file in original_scope.glob("*.thumbnail")} == current - initial


@pytest.mark.postgres
def test_an_unreadable_original_does_not_repeatedly_block_saved_classification(inference_env, caplog):
    from tests.identification.test_identification_results_postgres_integration import _seed_legacy_result

    env = inference_env
    classification_id = _seed_legacy_result(env, status="SUCCEEDED")
    _record_source(env, env.source)
    env.source.rename(env.root / "offloaded.tif")
    root = env.root / "thumbnail-cache"

    _warm_available_sources(env, root)

    owned = root / str(env.user.id)
    assert not (owned / "original" / str(env.image_id)).exists()
    assert list((owned / "classification" / classification_id).glob("*.thumbnail"))
    assert sum("报告缩略图预备失败" in record.message for record in caplog.records) == 1
