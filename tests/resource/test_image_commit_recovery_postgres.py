import asyncio
import hashlib
import json
import os
import time
from contextlib import asynccontextmanager
from datetime import date
from io import BytesIO
from pathlib import Path

import pytest
from sqlalchemy import select

from crud.image import records as crud_images
from models.images import BoundaryFile, Image
from models.users import User
from services.image import lifecycle
from services.image import storage, upload_sessions
from services.image.errors import WorkflowConflictError, WorkflowInputError
from services.resource import cleanup, recovery
from tests.support.accounts import VERIFIED_PHONE, authorization, login
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


@pytest.fixture
def image_storage(monkeypatch, tmp_path):
    images = tmp_path / "images"
    boundaries = tmp_path / "boundaries"
    journals = tmp_path / "operations"
    images.mkdir()
    boundaries.mkdir()
    monkeypatch.setattr(storage, "IMAGE_DIR", images)
    monkeypatch.setattr(storage, "SHAPEFILE_DIR", boundaries)
    monkeypatch.setattr(cleanup, "OPERATION_DIR", journals)
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")
    layers = set()

    async def delete_layer(name):
        layers.discard(name)

    async def publish_layer(path, name):
        assert path.is_file()
        layers.add(name)
        return f"https://example.test/wms/{name}"

    monkeypatch.setattr(cleanup, "delete_geotiff_layer", delete_layer)
    monkeypatch.setattr(lifecycle, "publish_geotiff_layer", publish_layer)
    monkeypatch.setattr(lifecycle, "get_tif_bbox_wgs84", lambda path: [1, 2, 3, 4])
    return images, boundaries, journals, layers


async def _owner(sessions):
    async with sessions() as db:
        return await db.scalar(select(User.id).order_by(User.id).limit(1))


async def _prepare_image(sessions, user_id, storage, *, has_boundary=True):
    images, boundaries, _, layers = storage
    image_path = images / "original.tif"
    image_path.write_bytes(b"original raster")
    layer_name = "original-layer"
    layers.add(layer_name)
    files = [boundaries / f"original.{suffix}" for suffix in ("shp", "dbf", "prj")] if has_boundary else []
    for path in files:
        path.write_bytes(b"original boundary")
    async with sessions.begin() as db:
        image = Image(user_id=user_id, image_name="river", region_code="3206",
                      img_path=str(image_path), layer_name=layer_name)
        db.add(image)
        await db.flush()
        if files:
            db.add(BoundaryFile(image_id=image.id, shp_path=str(files[0]),
                                dbf_path=str(files[1]), prj_path=str(files[2])))
        return image.id, [image_path, *files]


async def _upload(user_id):
    raster = b"uploaded raster"
    session = upload_sessions.begin_upload_session(
        user_id, file_name="new.tif", file_size=len(raster), chunk_size=len(raster),
        total_chunks=1, file_hash=hashlib.md5(raster).hexdigest(),
    )
    await upload_sessions.save_upload_chunk(user_id, session["upload_id"], 0, BytesIO(raster))
    return session["upload_id"]


def _boundary_upload():
    return [(f"new.{suffix}", BytesIO(b"new boundary")) for suffix in ("shp", "dbf", "prj")]


def _lose_confirmation(monkeypatch, db):
    commit = db.commit

    async def lost_confirmation():
        await commit()
        raise OSError("commit confirmation lost")

    monkeypatch.setattr(db, "commit", lost_confirmation)


@pytest.mark.parametrize("has_populated_boundary,capture_date", [
    (True, "Sat Aug 29 2026 00:00:00 GMT+0800 (China Standard Time)"),
    (False, "2026-08-29T12:00:00+08:00"),
])
def test_boundary_edit_reuses_the_displayed_record_or_first_empty_record(
    account_database, image_storage, has_populated_boundary, capture_date,
):
    client, _, _, sessions = account_database
    headers = authorization(login(client, VERIFIED_PHONE))

    async def exercise():
        _, boundaries, _, _ = image_storage
        user_id = await _owner(sessions)
        image_id, _ = await _prepare_image(sessions, user_id, image_storage, has_boundary=False)
        old_shp, shared_dbf, other_prj = [boundaries / name for name in ("old.shp", "shared.dbf", "other.prj")]
        if has_populated_boundary:
            for path in (old_shp, shared_dbf, other_prj):
                path.write_bytes(b"existing boundary")

        async with sessions.begin() as db:
            empty = BoundaryFile(image_id=image_id)
            db.add(empty)
            await db.flush()
            first_id = empty.id
            selected = BoundaryFile(
                image_id=image_id,
                shp_path=str(old_shp) if has_populated_boundary else None,
                dbf_path=str(shared_dbf) if has_populated_boundary else None,
            )
            db.add(selected)
            await db.flush()
            second_id = selected.id
            if has_populated_boundary:
                unused = BoundaryFile(image_id=image_id, dbf_path=str(shared_dbf), prj_path=str(other_prj))
                db.add(unused)
                await db.flush()
                unused_id = unused.id

        endpoint = f"/api/images/{image_id}"
        before = client.get(endpoint, headers=headers)
        assert before.status_code == 200, before.text
        assert before.json()["data"]["shp_path"] == ("old.shp" if has_populated_boundary else None)

        edited = client.put(endpoint, headers=headers, data={"captureDate": capture_date}, files=[
            ("boundaryFiles", item) for item in _boundary_upload()
        ])
        assert edited.status_code == 200, edited.text
        assert edited.json()["data"]["capture_date"] == "2026-08-29"
        assert edited.json()["data"]["shp_path"] == "boundary.shp"
        await recovery.recover_cleanup_operations(sessions)

        after = client.get(endpoint, headers=headers)
        assert after.status_code == 200, after.text
        assert after.json()["data"]["shp_path"] == "boundary.shp"

        async with sessions() as db:
            image = await crud_images.get_image_by_id(db, image_id, user_id)
            assert image.capture_date == date(2026, 8, 29)
            by_id = {row.id: row for row in image.boundary_files}
            assert set(by_id) == ({first_id, second_id, unused_id} if has_populated_boundary else {first_id, second_id})
            edited = by_id[second_id if has_populated_boundary else first_id]
            for path in (edited.shp_path, edited.dbf_path, edited.prj_path):
                assert Path(path).read_bytes() == b"new boundary"
            empty = by_id[first_id if has_populated_boundary else second_id]
            assert (empty.shp_path, empty.dbf_path, empty.prj_path) == (None, None, None)
            if has_populated_boundary:
                unused = by_id[unused_id]
                assert (unused.shp_path, unused.dbf_path, unused.prj_path) == (None, str(shared_dbf), str(other_prj))

        if has_populated_boundary:
            assert not old_shp.exists()
            assert shared_dbf.read_bytes() == b"existing boundary"
            assert other_prj.read_bytes() == b"existing boundary"

    asyncio.run(exercise())


def test_delete_rejects_an_outside_path_in_any_boundary_record(account_database, image_storage, tmp_path):
    _, _, _, sessions = account_database

    async def exercise():
        _, _, journals, _ = image_storage
        user_id = await _owner(sessions)
        image_id, assets = await _prepare_image(sessions, user_id, image_storage)
        outside = tmp_path / "outside.shp"
        outside.write_bytes(b"outside boundary")
        async with sessions.begin() as db:
            db.add(BoundaryFile(image_id=image_id, shp_path=str(outside)))

        async with sessions() as db:
            with pytest.raises(WorkflowInputError, match="影像文件的存放位置异常"):
                await lifecycle.delete_image(db, user_id, image_id)

        async with sessions() as db:
            image = await crud_images.get_image_by_id(db, image_id, user_id)
            assert image is not None and len(image.boundary_files) == 2
        assert outside.read_bytes() == b"outside boundary"
        assert all(path.is_file() for path in assets)
        assert not list(journals.glob("*.json"))

    asyncio.run(exercise())


def test_delete_with_lost_commit_confirmation_keeps_recoverable_cleanup(
    account_database, image_storage, monkeypatch,
):
    _, _, _, sessions = account_database

    async def exercise():
        _, _, journals, layers = image_storage
        user_id = await _owner(sessions)
        image_id, assets = await _prepare_image(sessions, user_id, image_storage)
        async with sessions() as db:
            _lose_confirmation(monkeypatch, db)
            with pytest.raises(OSError, match="commit confirmation lost"):
                await lifecycle.delete_image(db, user_id, image_id)

        async with sessions() as db:
            assert await crud_images.get_image_by_id(db, image_id, user_id) is None
        assert list(journals.glob("*.json")) or not any(path.exists() for path in assets)

        unlink = Path.unlink

        def occupied(path, *args, **kwargs):
            if path == assets[0]:
                raise PermissionError("raster is in use")
            return unlink(path, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(Path, "unlink", occupied)
            await recovery.recover_cleanup_operations(sessions)
            assert assets[0].exists()
            assert not any(path.exists() for path in assets[1:])
            assert not layers
            assert list(journals.glob("*.json"))

        await recovery.recover_cleanup_operations(sessions)
        assert not any(path.exists() for path in assets)
        assert not layers
        assert not list(journals.glob("*.json"))

    asyncio.run(exercise())


def test_create_with_lost_commit_confirmation_preserves_current_assets(
    account_database, image_storage, monkeypatch,
):
    _, _, _, sessions = account_database

    async def exercise():
        images, boundaries, _, layers = image_storage
        user_id = await _owner(sessions)
        upload_id = await _upload(user_id)
        args = (user_id, upload_id, "river", 10, lambda: date(2026, 1, 1), "satellite", "tif", "3206")
        async with sessions() as db:
            _lose_confirmation(monkeypatch, db)
            with pytest.raises(OSError, match="commit confirmation lost"):
                await lifecycle.create_image(db, *args, _boundary_upload())

        assert len(list(images.glob("*.tif"))) == 1
        assert len(list(boundaries.glob("*/*"))) == 3
        assert len(layers) == 1
        await recovery.recover_cleanup_operations(sessions)
        await recovery.recover_cleanup_operations(sessions)
        async with sessions() as db:
            image = await lifecycle.create_image(db, *args, _boundary_upload())
        assert image.layer_name in layers
        assert len(list(images.glob("*.tif"))) == 1
        assert len(list(boundaries.glob("*/*"))) == 3

    asyncio.run(exercise())


@pytest.mark.parametrize("upload_tiff,had_boundary", [(True, True), (False, True), (False, False)])
def test_edit_with_lost_commit_confirmation_keeps_the_new_version(
    account_database, image_storage, monkeypatch, upload_tiff, had_boundary,
):
    _, _, _, sessions = account_database

    async def exercise():
        images, boundaries, journals, layers = image_storage
        user_id = await _owner(sessions)
        image_id, old_assets = await _prepare_image(
            sessions, user_id, image_storage, has_boundary=had_boundary,
        )
        upload_id = await _upload(user_id) if upload_tiff else None
        async with sessions() as db:
            _lose_confirmation(monkeypatch, db)
            with pytest.raises(OSError, match="commit confirmation lost"):
                await lifecycle.edit_image(
                    db, user_id, image_id, upload_id, None, None, lambda: None, None,
                    None, None, _boundary_upload(),
                )

        if upload_id is None:
            assert list(journals.glob("*.json"))
        async with sessions() as db:
            image = await crud_images.get_image_by_id(db, image_id, user_id)
            boundary = image.boundary_files[0]
            assert image.layer_name in layers
        await recovery.recover_cleanup_operations(sessions)
        await recovery.recover_cleanup_operations(sessions)
        assert not list(journals.glob("*.json"))
        assert {str(path) for path in boundaries.glob("*/*")} == {
            boundary.shp_path, boundary.dbf_path, boundary.prj_path,
        }
        assert {str(path) for path in images.glob("*.tif")} == {image.img_path}
        assert old_assets[0].exists() is not upload_tiff
        assert layers == {image.layer_name}

    asyncio.run(exercise())


def test_expiry_and_recovery_defer_an_inflight_upload_then_retry_rollback_cleanup(
    account_database, image_storage, monkeypatch,
):
    _, _, _, sessions = account_database

    async def exercise():
        images, boundaries, _, layers = image_storage
        user_id = await _owner(sessions)
        upload_id = await _upload(user_id)
        in_commit = asyncio.Event()
        release_commit = asyncio.Event()

        async def insert_then_rollback():
            async with sessions() as db:
                async def rollback_in_commit():
                    in_commit.set()
                    await release_commit.wait()
                    raise OSError("commit interrupted before sending")

                monkeypatch.setattr(db, "commit", rollback_in_commit)
                with pytest.raises(OSError, match="commit interrupted before sending"):
                    await lifecycle.create_image(
                        db, user_id, upload_id, "river", 10, lambda: date(2026, 1, 1), "satellite", "tif", "3206",
                        _boundary_upload(),
                    )

        request = asyncio.create_task(insert_then_rollback())
        try:
            await asyncio.wait_for(in_commit.wait(), timeout=5)
            directory = upload_sessions.session_dir(upload_id)
            expired = time.time() - upload_sessions.UPLOAD_TTL_SECONDS - 10
            for name in (upload_sessions.SESSION_META_FILE, upload_sessions.COMPLETE_LOCK_FILE):
                os.utime(directory / name, (expired, expired))
            upload_sessions.cleanup_expired_tmp_uploads()
            assert directory.is_dir()
            await asyncio.wait_for(recovery.recover_cleanup_operations(sessions), timeout=5)
            assert list(images.glob("*.tif"))
            assert list(boundaries.glob("*/*"))
            assert layers
        finally:
            release_commit.set()
            await request

        @asynccontextmanager
        async def disconnected():
            raise OSError("verification temporarily unavailable")
            yield

        await recovery.recover_cleanup_operations(disconnected)
        assert upload_sessions.load_session(upload_id)["status"] == "completing"
        assert list(images.glob("*.tif"))
        assert list(boundaries.glob("*/*"))
        assert layers

        async def unavailable_geoserver(name):
            raise OSError("GeoServer temporarily unavailable")

        with monkeypatch.context() as fault:
            fault.setattr(cleanup, "delete_geotiff_layer", unavailable_geoserver)
            await recovery.recover_cleanup_operations(sessions)
            assert layers
            assert upload_sessions.load_session(upload_id)["status"] == "completing"

        await recovery.recover_cleanup_operations(sessions)
        await recovery.recover_cleanup_operations(sessions)
        assert not list(images.glob("*.tif"))
        assert not list(boundaries.glob("*/*"))
        assert not layers
        assert upload_sessions.load_session(upload_id)["status"] == "uploading"

    asyncio.run(exercise())


def test_periodic_recovery_reads_legacy_records_and_preserves_shared_assets(
    account_database, image_storage, monkeypatch,
):
    _, _, _, sessions = account_database

    async def exercise():
        images, boundaries, journals, layers = image_storage
        classification_root = images.parent / "classifications"
        artifact_root = images.parent / "artifacts"
        monkeypatch.setenv("CLASSIFICATION_RESULT_DIR", str(classification_root))
        monkeypatch.setenv("CHANGE_RESULT_ARTIFACT_DIR", str(artifact_root))
        user_id = await _owner(sessions)
        image_id, assets = await _prepare_image(sessions, user_id, image_storage, has_boundary=False)
        current_boundary = boundaries / "legacy-boundary"
        current_boundary.mkdir()
        shp, dbf, prj = [current_boundary / f"boundary.{suffix}" for suffix in ("shp", "dbf", "prj")]
        for path in (shp, dbf, prj):
            path.write_bytes(b"boundary still current after another TIFF change")
        unrelated = current_boundary / "keep.txt"
        unrelated.write_bytes(b"unrelated")
        async with sessions.begin() as db:
            db.add(BoundaryFile(image_id=image_id, shp_path=str(shp), dbf_path=str(dbf), prj_path=str(prj)))
            db.add(Image(user_id=user_id, image_name="shared", img_path=str(assets[0]), layer_name="original-layer"))

        unused = images / "legacy-unused.tif"
        unused.write_bytes(b"superseded")
        layers.update(("legacy-unused-layer", "legacy-delayed-layer"))
        journals.mkdir()
        operation_id = "a" * 32
        # Version before this fix could write compensation for a successful commit.
        (journals / f"{operation_id}.json").write_text(json.dumps({
            "operation_id": operation_id, "status": "cleanup_pending", "kind": "compensation",
            "user_id": user_id, "image_ids": [], "image_paths": [str(assets[0])],
            "boundary_paths": [str(shp)], "layer_names": ["original-layer", "legacy-delayed-layer"],
        }), encoding="utf-8")
        binary_result_id = "b" * 32
        binary_directory = artifact_root / "binary-change" / binary_result_id
        binary_directory.mkdir(parents=True)
        (binary_directory / "binary.tif").write_bytes(b"old binary result")
        await asyncio.sleep(1.05)
        legacy_binary_journal = journals / f"{binary_result_id}.json"
        legacy_binary_journal.write_text(json.dumps({
            "operation_id": binary_result_id, "status": "prepared", "kind": "binary_history_delete",
            "user_id": user_id, "image_ids": [], "image_paths": [], "boundary_paths": [], "layer_names": [],
            "binary_result_ids": [binary_result_id], "created_at": int(time.time()),
        }), encoding="utf-8")
        identification_directory = classification_root / "superseded-identification"
        identification_directory.mkdir(parents=True)
        (identification_directory / "valid_mask.tif").write_bytes(b"new operation target")
        async with sessions.begin() as db:
            await cleanup.prepare_history_cleanup(
                db, user_id, identification_artifacts=((identification_directory.name, None, None),),
                comparison_result_ids=(), binary_result_ids=(),
            )

        upload_id = await _upload(user_id)
        meta = upload_sessions.load_session(upload_id)
        meta.update(status="completing", operation=f"edit:{image_id}", result_image_id=image_id,
                    tif_path=str(unused), boundary_dir=str(current_boundary), layer_name="legacy-unused-layer")
        upload_sessions.save_session(upload_id, meta)
        (upload_sessions.session_dir(upload_id) / upload_sessions.COMPLETE_LOCK_FILE).write_bytes(b"")
        orphan_removed = asyncio.Event()
        layer_available = False

        async def observe_removal(name):
            if name == "legacy-delayed-layer" and not layer_available:
                raise RuntimeError("模拟 GeoServer 暂不可用")
            layers.remove(name)
            if name == "legacy-unused-layer":
                orphan_removed.set()

        monkeypatch.setattr(cleanup, "delete_geotiff_layer", observe_removal)
        recovery.start_cleanup_task(sessions)
        try:
            await asyncio.wait_for(orphan_removed.wait(), timeout=5)
        finally:
            await recovery.stop_cleanup_task()
        assert list(journals.glob("*.json")) == [journals / f"{operation_id}.json"]
        assert not binary_directory.exists() and not identification_directory.exists()
        assert "legacy-delayed-layer" in layers
        await recovery.recover_cleanup_operations(sessions)
        assert list(journals.glob("*.json")) == [journals / f"{operation_id}.json"]
        layer_available = True
        await recovery.recover_cleanup_operations(sessions)
        assert not unused.exists()
        assert layers == {"original-layer"}
        assert all(path.exists() for path in (*assets, shp, dbf, prj, unrelated))
        assert not list(journals.glob("*.json"))
        assert not (upload_sessions.session_dir(upload_id) / upload_sessions.COMPLETE_LOCK_FILE).exists()

    asyncio.run(exercise())


def test_legacy_session_cannot_clean_boundary_files_outside_shapefile_root(
    account_database, image_storage,
):
    _, _, _, sessions = account_database

    async def exercise():
        images, _, _, _ = image_storage
        outside = images / "boundary.shp"
        outside.write_bytes(b"outside shapefile root")
        user_id = await _owner(sessions)
        upload_id = await _upload(user_id)
        meta = upload_sessions.load_session(upload_id)
        meta.update(status="completing", operation="create", result_image_id=-1, boundary_dir=str(images))
        upload_sessions.save_session(upload_id, meta)
        await recovery.recover_cleanup_operations(sessions)
        assert outside.read_bytes() == b"outside shapefile root"
        assert upload_sessions.load_session(upload_id)["status"] == "completing"

    asyncio.run(exercise())


@pytest.mark.parametrize("timing", ["known-newer", "same-second", "unknown-identity"])
def test_legacy_prepared_cleanup_needs_a_persisted_timestamp(account_database, image_storage, timing):
    _, _, _, sessions = account_database

    async def exercise():
        images, _, journals, _ = image_storage
        image = images / "legacy-path.tif"
        image.write_bytes(b"keep replacement")
        operation_id = "a" * 32
        journals.mkdir()
        journal = journals / f"{operation_id}.json"
        payload = {
            "operation_id": operation_id, "kind": "image_delete", "status": "prepared",
            "user_id": await _owner(sessions), "image_paths": [str(image)],
        }
        if timing == "known-newer":
            payload["created_at"] = int(time.time()) - 2
        elif timing == "same-second":
            stats = image.stat()
            payload["created_at"] = max(stats.st_mtime_ns, stats.st_ctime_ns) // 1_000_000_000
        journal.write_text(json.dumps(payload), encoding="utf-8")
        for _ in range(2):
            await recovery.recover_cleanup_operations(sessions)

        assert image.read_bytes() == b"keep replacement"
        assert journal.exists() == (timing != "known-newer")

    asyncio.run(exercise())


def test_late_upload_chunk_does_not_expand_legacy_session_asset_ownership(account_database, image_storage):
    _, _, _, sessions = account_database

    async def exercise():
        images, boundaries, _, _ = image_storage
        uploaded = images / "legacy.tif"
        boundary = boundaries / "legacy-boundary" / "boundary.shp"
        boundary.parent.mkdir()
        for path in (uploaded, boundary):
            path.write_bytes(b"original upload")
        # The seconds-precision journal must be strictly later than the original files.
        await asyncio.sleep(1.05)
        user_id = await _owner(sessions)
        upload_id = upload_sessions.begin_upload_session(
            user_id, file_name=uploaded.name, file_size=1, chunk_size=1, total_chunks=1, file_hash="a" * 32,
        )["upload_id"]
        meta = upload_sessions.load_session(upload_id)
        meta.update(status="completing", operation="create", result_image_id=-1, tif_path=str(uploaded),
                    boundary_dir=str(boundary.parent))
        upload_sessions.save_session(upload_id, meta)
        recorded_at = meta["updated_at"]

        await asyncio.sleep(1.05)
        replacement = images / "replacement.tif"
        replacement.write_bytes(b"replacement")
        replacement.replace(uploaded)
        await asyncio.sleep(0.05)
        await upload_sessions.save_upload_chunk(user_id, upload_id, 0, BytesIO(b"x"))
        metadata = upload_sessions.session_dir(upload_id) / upload_sessions.SESSION_META_FILE
        assert upload_sessions.load_session(upload_id)["updated_at"] == recorded_at
        assert metadata.stat().st_mtime_ns > uploaded.stat().st_mtime_ns

        await recovery.recover_cleanup_operations(sessions)

        assert uploaded.read_bytes() == b"replacement"
        assert not boundary.exists()
        assert upload_sessions.load_session(upload_id)["status"] == "uploading"

    asyncio.run(exercise())


def test_rewritten_legacy_upload_retains_assets_with_uncertain_identity(account_database, image_storage, caplog):
    _, _, _, sessions = account_database

    async def exercise():
        images, boundaries, _, _ = image_storage
        known_old = images / "old.tif"
        known_old.write_bytes(b"predates the entire upload")
        await asyncio.sleep(1.05)
        user_id = await _owner(sessions)
        upload_id = await _upload(user_id)
        uncertain = boundaries / "boundary.shp"
        uncertain.write_bytes(b"possibly replaced during a prior retry")
        meta = upload_sessions.load_session(upload_id)
        meta.update(status="completed", operation="edit:-1", result_image_id=-1,
                    old_tif_path=str(known_old), old_boundary_paths=[str(uncertain)])
        upload_sessions.save_session(upload_id, meta)

        for _ in range(2):
            await recovery.recover_cleanup_operations(sessions)

        assert not known_old.exists()
        assert uncertain.read_bytes() == b"possibly replaced during a prior retry"
        assert upload_sessions.load_session(upload_id)["old_boundary_paths"] == [str(uncertain)]
        assert sum(upload_id in record.message and "原文件身份" in record.message for record in caplog.records) == 1

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["publication", "commit"])
def test_edit_failure_before_commit_compensates_only_uncommitted_assets(
    account_database, image_storage, monkeypatch, failure,
):
    _, _, _, sessions = account_database

    async def exercise():
        images, boundaries, journals, layers = image_storage
        user_id = await _owner(sessions)
        image_id, original_assets = await _prepare_image(sessions, user_id, image_storage)
        upload_id = await _upload(user_id)

        async def fail_publication(path, name):
            layers.add(name)
            raise OSError("GeoServer publication interrupted")

        async def fail_commit():
            raise OSError("commit interrupted before sending")

        async with sessions() as db:
            if failure == "publication":
                monkeypatch.setattr(lifecycle, "publish_geotiff_layer", fail_publication)
            else:
                monkeypatch.setattr(db, "commit", fail_commit)
            with pytest.raises(OSError, match="publication interrupted|commit interrupted before sending"):
                await lifecycle.edit_image(
                    db, user_id, image_id, upload_id, None, None, lambda: None, None,
                    None, None, _boundary_upload(),
                )
        if failure == "commit":
            assert upload_sessions.load_session(upload_id)["status"] == "completing"
            await recovery.recover_cleanup_operations(sessions)
        async with sessions() as db:
            image = await crud_images.get_image_by_id(db, image_id, user_id)
            assert image.img_path == str(original_assets[0])
        assert list(images.glob("*.tif")) == original_assets[:1]
        assert set(boundaries.rglob("*")) == set(original_assets[1:])
        assert layers == {"original-layer"}
        assert not list(journals.glob("*.json"))
        assert upload_sessions.load_session(upload_id)["status"] == "uploading"

    asyncio.run(exercise())


@pytest.mark.parametrize("operation", ["create", "edit"])
def test_superseded_upload_cannot_reapply_an_older_tiff(
    account_database, image_storage, monkeypatch, operation,
):
    _, _, _, sessions = account_database

    async def exercise():
        images, boundaries, _, layers = image_storage
        user_id = await _owner(sessions)
        upload_id = await _upload(user_id)
        image_id = None
        if operation == "edit":
            image_id, _ = await _prepare_image(sessions, user_id, image_storage)

        async def complete_first_upload(db):
            if operation == "create":
                return await lifecycle.create_image(
                    db, user_id, upload_id, "river", 10, lambda: date(2026, 1, 1), "satellite", "tif", "3206",
                    _boundary_upload(),
                )
            return await lifecycle.edit_image(
                db, user_id, image_id, upload_id, None, None, lambda: None, None,
                None, None, _boundary_upload(),
            )

        async with sessions() as db:
            _lose_confirmation(monkeypatch, db)
            with pytest.raises(OSError, match="commit confirmation lost"):
                await complete_first_upload(db)

        first_result = upload_sessions.load_session(upload_id)
        image_id = first_result["result_image_id"]
        replacement_upload = await _upload(user_id)
        async with sessions() as db:
            current = await lifecycle.edit_image(
                db, user_id, image_id, replacement_upload, None, None, lambda: None, None,
                None, None, None,
            )

        await recovery.recover_cleanup_operations(sessions)
        await recovery.recover_cleanup_operations(sessions)
        async with sessions() as db:
            with pytest.raises(WorkflowConflictError, match="未找到上次上传生成的影像记录"):
                await complete_first_upload(db)

        recovered = upload_sessions.load_session(upload_id)
        assert recovered["result_image_id"] == image_id
        assert recovered["tif_path"] == first_result["tif_path"]
        assert {str(path) for path in images.glob("*.tif")} == {current.img_path}
        assert {path.parent for path in boundaries.glob("*/*")} == {Path(first_result["boundary_dir"])}
        assert layers == {current.layer_name}

    asyncio.run(exercise())


@pytest.mark.parametrize("failed_asset", ["tiff", "boundary"])
def test_failed_asset_write_retries_files_that_cannot_be_removed_immediately(
    account_database, image_storage, monkeypatch, failed_asset,
):
    _, _, _, sessions = account_database

    class InterruptedBoundary(BytesIO):
        def read(self, size=-1):
            if self.tell():
                raise OSError("boundary write interrupted")
            return super().read(size)

    async def exercise():
        images, boundaries, journals, layers = image_storage
        user_id = await _owner(sessions)
        upload_id = await _upload(user_id)
        real_unlink = os.unlink

        def occupied(path, *args, **kwargs):
            asset = Path(path)
            target = asset.name == "boundary.dbf.tmp" if failed_asset == "boundary" else (
                asset.parent == images and asset.suffix == ".tif"
            )
            if target:
                raise PermissionError("asset is in use")
            return real_unlink(path, *args, **kwargs)

        def unreadable_tiff(path):
            raise OSError("cannot read TIFF bounds")

        boundary_files = _boundary_upload()
        with monkeypatch.context() as fault:
            fault.setattr(os, "unlink", occupied)
            if failed_asset == "tiff":
                fault.setattr(lifecycle, "get_tif_bbox_wgs84", unreadable_tiff)
            else:
                boundary_files[1] = ("new.dbf", InterruptedBoundary(b"partial boundary"))
            async with sessions() as db:
                with pytest.raises(OSError, match="cannot read TIFF bounds|boundary write interrupted"):
                    await lifecycle.create_image(
                        db, user_id, upload_id, "river", 10, lambda: date(2026, 1, 1),
                        "satellite", "tif", "3206", boundary_files,
                    )
            assert list(journals.glob("*.json"))

        await recovery.recover_cleanup_operations(sessions)
        assert not list(journals.glob("*.json"))
        assert not list(images.iterdir())
        assert not list(boundaries.iterdir())
        assert not layers

    asyncio.run(exercise())
