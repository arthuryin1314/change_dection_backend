import asyncio
import hashlib
import json
import os
import time
from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import numpy as np
import pytest
import rasterio
from rasterio.transform import Affine, from_origin
from sqlalchemy import select

from crud.image import records as crud_images
from crud.image.upload_receipts import get_receipt
from models.images import Image
from models.users import User
from schemas.image.contracts import UploadSessionRequest
from services.image import lifecycle, map_publications, mutations, storage, upload_receipts, upload_sessions
from services.image.errors import WorkflowConflictError
from services.image.source_metadata import ImageSource
from services.resource import cleanup, recovery
from tests.support.accounts import VERIFIED_PHONE, authorization, login
from tests.support.boundaries import add_legacy_attachment, create_legacy_attachments, legacy_attachments_for
from tests.support.postgres import POSTGRES_MARKS
from tests.support.rasters import write_raster


pytestmark = POSTGRES_MARKS
RESOLUTION = (Decimal("10"), Decimal("10"))


@pytest.fixture(name="account_database")
def legacy_account_database(account_database):
    asyncio.run(create_legacy_attachments(account_database[-1]))
    return account_database


@pytest.fixture
def real_image_storage(monkeypatch, tmp_path):
    images = tmp_path / "images"
    boundaries = tmp_path / "boundaries"
    journals = tmp_path / "operations"
    images.mkdir()
    boundaries.mkdir()
    monkeypatch.setattr(storage, "IMAGE_DIR", images)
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
    monkeypatch.setattr(map_publications, "publish_geotiff_layer", publish_layer)
    return images, boundaries, journals, layers


@pytest.fixture
def image_storage(monkeypatch, real_image_storage):
    monkeypatch.setattr(lifecycle, "read_image_source", lambda path: ImageSource([1, 2, 3, 4], {}))
    return real_image_storage


async def _owner(sessions):
    async with sessions() as db:
        return await db.scalar(select(User.id).order_by(User.id).limit(1))


async def _wait_for_layer(sessions, user_id, image_id):
    async with asyncio.timeout(5):
        while True:
            async with sessions() as db:
                image = await crud_images.get_image_by_id(db, image_id, user_id)
                if image is not None and image.layer_name is not None:
                    return image
            await asyncio.sleep(0.025)


def _wait_for_ready_detail(client, headers, endpoint):
    deadline = time.monotonic() + 5
    while time.monotonic() < deadline:
        image = client.get(endpoint, headers=headers).json()["data"]
        if image["map_status"] == "ready":
            return image
        time.sleep(0.025)
    pytest.fail("等待地图就绪超时")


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
            await add_legacy_attachment(db, image.id, shp_path=str(files[0]),
                                        dbf_path=str(files[1]), prj_path=str(files[2]))
        return image.id, [image_path, *files]


async def _upload(user_id, raster=b"uploaded raster"):
    session = upload_sessions.begin_upload_session(
        user_id, file_name="new.tif", file_size=len(raster), chunk_size=len(raster),
        total_chunks=1, file_hash=hashlib.md5(raster).hexdigest(),
    )
    upload_sessions.save_upload_chunk(user_id, session["upload_id"], 0, BytesIO(raster))
    return session["upload_id"]


async def _upload_replacement(sessions, user_id, image_id, raster=b"uploaded raster"):
    upload_id = uuid4().hex
    async with sessions() as db:
        preview = await mutations.preview(db, user_id, image_id)
        await upload_receipts.begin(db, user_id, upload_id, UploadSessionRequest(
            uploadId=upload_id, purpose="replace", targetImageId=image_id, targetImageVersion=preview.image_version,
            fileName="new.tif", fileSize=len(raster), chunkSize=len(raster), totalChunks=1,
            hashAlgorithm="md5", fileHash=hashlib.md5(raster).hexdigest(),
        ))
        receipt = await get_receipt(db, user_id, upload_id)
        assert receipt is not None
        storage_id = receipt.storage_id
    upload_sessions.save_upload_chunk(user_id, storage_id, 0, BytesIO(raster))
    return upload_id, storage_id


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
def test_editing_metadata_preserves_legacy_boundary_associations(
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

        def paths_by_id(rows):
            return {row.id: (row.shp_path, row.dbf_path, row.prj_path) for row in rows}

        async with sessions.begin() as db:
            legacy_rows = [await add_legacy_attachment(db, image_id)]
            if has_populated_boundary:
                legacy_rows.extend([
                    await add_legacy_attachment(db, image_id, shp_path=str(old_shp), dbf_path=str(shared_dbf)),
                    await add_legacy_attachment(db, image_id, dbf_path=str(shared_dbf), prj_path=str(other_prj)),
                ])
            expected_paths = paths_by_id(legacy_rows)

        endpoint = f"/api/images/{image_id}"
        before = client.get(endpoint, headers=headers)
        assert before.status_code == 200, before.text
        boundary_keys = {"shp_path", "dbf_path", "prj_path"}
        assert boundary_keys.isdisjoint(before.json()["data"])
        edited = client.put(endpoint, headers=headers, data={"captureDate": capture_date}, files=[
            ("boundaryFiles", ("ignored.shp", b"attachment from an older client")),
        ])
        assert edited.status_code == 200, edited.text
        assert edited.json()["data"]["capture_date"] == "2026-08-29"
        assert boundary_keys.isdisjoint(edited.json()["data"])
        await recovery.recover_cleanup_operations(sessions)

        after = client.get(endpoint, headers=headers)
        assert after.status_code == 200, after.text
        assert boundary_keys.isdisjoint(after.json()["data"])

        async with sessions() as db:
            image = await crud_images.get_image_by_id(db, image_id, user_id)
            assert image is not None
            assert image.capture_date == date(2026, 8, 29)
            rows = await legacy_attachments_for(db, image_id)
            assert paths_by_id(rows) == expected_paths
        expected_files = {old_shp, shared_dbf, other_prj} if has_populated_boundary else set()
        assert set(boundaries.rglob("*")) == expected_files
        assert all(path.read_bytes() == b"existing boundary" for path in expected_files)

    asyncio.run(exercise())


@pytest.mark.parametrize("overlaps_original", [False, True])
def test_deleting_an_image_preserves_legacy_boundary_files(
    account_database, image_storage, tmp_path, overlaps_original,
):
    _, _, _, sessions = account_database

    async def exercise():
        _, _, journals, _ = image_storage
        user_id = await _owner(sessions)
        image_id, assets = await _prepare_image(sessions, user_id, image_storage)
        outside = tmp_path / "outside.shp"
        outside.write_bytes(b"outside boundary")
        async with sessions.begin() as db:
            await add_legacy_attachment(db, image_id, shp_path=str(outside),
                                        dbf_path=str(assets[0]) if overlaps_original else None)

        async with sessions() as db:
            preview = await mutations.preview(db, user_id, image_id)
            await lifecycle.delete_image(db, user_id, image_id, preview.image_version, token_version=0)

        async with sessions() as db:
            assert await crud_images.get_image_by_id(db, image_id, user_id) is None
            assert not await legacy_attachments_for(db, image_id)
        assert outside.read_bytes() == b"outside boundary"
        assert assets[0].exists() == overlaps_original
        assert all(path.read_bytes() == b"original boundary" for path in assets[1:])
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
                preview = await mutations.preview(db, user_id, image_id)
                await lifecycle.delete_image(db, user_id, image_id, preview.image_version, token_version=0)

        async with sessions() as db:
            assert await crud_images.get_image_by_id(db, image_id, user_id) is None
        assert list(journals.glob("*.json")) or not assets[0].exists()

        unlink = Path.unlink

        def occupied(path, *args, **kwargs):
            if path == assets[0]:
                raise PermissionError("raster is in use")
            return unlink(path, *args, **kwargs)

        with monkeypatch.context() as fault:
            fault.setattr(Path, "unlink", occupied)
            await recovery.recover_cleanup_operations(sessions)
            assert assets[0].exists()
            assert all(path.read_bytes() == b"original boundary" for path in assets[1:])
            assert not layers
            assert list(journals.glob("*.json"))

        await recovery.recover_cleanup_operations(sessions)
        assert not assets[0].exists()
        assert all(path.read_bytes() == b"original boundary" for path in assets[1:])
        assert not layers
        assert not list(journals.glob("*.json"))

    asyncio.run(exercise())


def test_optional_metadata_can_be_empty_and_same_bytes_replacement_changes_version(
    account_database, image_storage,
):
    client, _, _, sessions = account_database
    images, _, _, layers = image_storage
    user = login(client, VERIFIED_PHONE)
    headers = authorization(user)
    user_id = user["userInfo"]["id"]
    raster = b"same uploaded raster"
    upload_id = asyncio.run(_upload(user_id, raster))
    created = client.post("/api/images", headers=headers, files={
        "uploadId": (None, upload_id), "imageName": (None, "原影像"), "captureDate": (None, "2026-01-01"),
        "resolutionX": (None, "0.8"), "resolutionY": (None, "1.2"),
    })
    assert created.status_code == 200, created.text
    original = created.json()["data"]
    assert (original["satellite"], original["image_type"], original["region_code"]) == (None, None, None)
    assert (original["resolution"], original["resolution_x"], original["resolution_y"]) == (None, "0.8", "1.2")
    assert original["content_version"]
    endpoint = f"/api/images/{original['id']}"
    original = _wait_for_ready_detail(client, headers, endpoint)
    assert original["layer_name"].startswith(f"image_map_{original['id']}_")
    edited = client.put(endpoint, headers=headers, files={
        "imageName": (None, "更正名称"), "resolutionX": (None, "0.8123"), "resolutionY": (None, "1.2"),
    })
    assert edited.status_code == 200, edited.text
    updated_details = client.get(endpoint, headers=headers).json()["data"]
    assert updated_details["content_version"] == original["content_version"]
    assert updated_details["layer_name"] == original["layer_name"]
    assert (images / original["img_path"]).read_bytes() == raster
    assert updated_details["resolution_x"] == "0.8123"

    replacement_id, _ = asyncio.run(_upload_replacement(sessions, user_id, original["id"], raster))
    replaced = client.put(endpoint, headers=headers, files={"uploadId": (None, replacement_id)})
    assert replaced.status_code == 200, replaced.text
    replacement = _wait_for_ready_detail(client, headers, endpoint)
    assert replacement["content_version"] and replacement["content_version"] != original["content_version"]
    assert replacement["layer_name"] != original["layer_name"]
    assert replacement["img_path"] != original["img_path"]
    assert replacement["region_code"] is None
    deadline = time.monotonic() + 5
    while (layers != {replacement["layer_name"]} or (images / original["img_path"]).exists()) and time.monotonic() < deadline:
        time.sleep(0.025)
    assert layers == {replacement["layer_name"]}
    assert [path.read_bytes() for path in images.glob("*.tif")] == [raster]
    catalog = client.get("/api/images", headers=headers).json()["data"]["items"]
    selection = next(record for record in catalog if record["id"] == original["id"])
    assert selection["content_version"] == replacement["content_version"]


def test_original_tiff_readings_follow_the_file_and_confirmed_metadata_remains_editable(
    account_database, real_image_storage, tmp_path,
):
    client, _, _, sessions = account_database
    user = login(client, VERIFIED_PHONE)
    headers = authorization(user)
    user_id = user["userInfo"]["id"]
    pixels = np.zeros((1, 2, 3), dtype=np.uint8)
    source = write_raster(
        tmp_path / "projected.tif", pixels, crs="EPSG:32651",
        transform=Affine(0, -1.23456789, 500000, 0.8123456, 0, 3200000),
    )
    with rasterio.open(source, "r+") as dataset:
        dataset.update_tags(ACQUISITION_DATETIME="2025-06-15T09:30:00+08:00", TIFFTAG_DATETIME="2026:02:03 10:20:30")
    upload_id = asyncio.run(_upload(user_id, source.read_bytes()))
    created = client.post("/api/images", headers=headers, files={
        "uploadId": (None, upload_id), "imageName": (None, "原影像"), "captureDate": (None, "2025-06-18"),
        "resolutionX": (None, "0.8"), "resolutionY": (None, "1.2"),
    })
    assert created.status_code == 200, created.text
    original = created.json()["data"]
    assert (original["resolution_x"], original["resolution_y"], original["capture_date"]) == ("0.8", "1.2", "2025-06-18")

    async def source_readings():
        async with sessions() as db:
            image = await crud_images.get_image_by_id(db, original["id"], user_id)
            return image.source_metadata

    projected = {
        "resolution_x": 0.8123456, "resolution_y": 1.23456789, "resolution_unit": "metre",
        "resolution_meters_per_unit": 1.0, "resolution_source": "geotiff_affine",
        "capture_date": "2025-06-15", "capture_date_source": "ACQUISITION_DATETIME",
    }
    assert asyncio.run(source_readings()) == projected

    endpoint = f"/api/images/{original['id']}"
    edited = client.put(endpoint, headers=headers, files={
        "captureDate": (None, "2025-06-19"), "resolutionX": (None, "1.3"), "resolutionY": (None, "2.1"),
    })
    assert edited.status_code == 200, edited.text
    updated = edited.json()["data"]
    assert (updated["resolution_x"], updated["resolution_y"], updated["capture_date"]) == ("1.3", "2.1", "2025-06-19")
    assert updated["content_version"] == original["content_version"]
    assert asyncio.run(source_readings()) == projected

    replacement = write_raster(
        tmp_path / "geographic.tif", pixels, crs="EPSG:4326", transform=from_origin(120, 31, 0.00001, 0.00005),
    )
    with rasterio.open(replacement, "r+") as dataset:
        dataset.update_tags(TIFFTAG_DATETIME="2025:06:19 09:30:00")
    upload_id, _ = asyncio.run(_upload_replacement(sessions, user_id, original["id"], replacement.read_bytes()))
    replaced = client.put(endpoint, headers=headers, files={
        "uploadId": (None, upload_id), "captureDate": (None, "2025-07-14"),
        "resolutionX": (None, "1.0"), "resolutionY": (None, "5.6"),
    })
    assert replaced.status_code == 200, replaced.text
    current = replaced.json()["data"]
    assert (current["resolution_x"], current["resolution_y"], current["capture_date"]) == ("1.0", "5.6", "2025-07-14")
    assert current["content_version"] != original["content_version"]
    assert asyncio.run(source_readings()) == {
        "resolution_x": 0.00001, "resolution_y": 0.00005, "resolution_unit": "degree",
        "resolution_meters_per_unit": None, "resolution_source": "geotiff_affine",
        "capture_date": None, "capture_date_source": None,
    }


def test_create_with_lost_commit_confirmation_preserves_current_assets(
    account_database, image_storage, monkeypatch,
):
    _, _, _, sessions = account_database

    async def exercise():
        images, boundaries, _, layers = image_storage
        user_id = await _owner(sessions)
        upload_id = await _upload(user_id)
        args = (user_id, upload_id, "river", RESOLUTION, lambda: date(2026, 1, 1), "satellite", "tif", "3206")
        async with sessions() as db:
            _lose_confirmation(monkeypatch, db)
            with pytest.raises(OSError, match="commit confirmation lost"):
                await lifecycle.create_image(db, *args)

        assert len(list(images.glob("*.tif"))) == 1
        assert not list(boundaries.iterdir())
        image_id = upload_sessions.load_session(upload_id)["result_image_id"]
        await _wait_for_layer(sessions, user_id, image_id)
        assert len(layers) == 1
        await recovery.recover_cleanup_operations(sessions)
        await recovery.recover_cleanup_operations(sessions)
        async with sessions() as db:
            image = await lifecycle.create_image(db, *args)
        assert image.layer_name in layers
        assert len(list(images.glob("*.tif"))) == 1
        assert not list(boundaries.iterdir())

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
        upload_id = None
        if upload_tiff:
            upload_id, _ = await _upload_replacement(sessions, user_id, image_id)
        async with sessions() as db:
            _lose_confirmation(monkeypatch, db)
            with pytest.raises(OSError, match="commit confirmation lost"):
                await lifecycle.edit_image(
                    db, user_id, image_id, upload_id, "renamed", None, lambda: None, None, None, None,
                    token_version=0,
                )

        if upload_tiff:
            await _wait_for_layer(sessions, user_id, image_id)
        async with sessions() as db:
            image = await crud_images.get_image_by_id(db, image_id, user_id)
            assert image is not None
            assert image.image_name == "renamed"
            assert image.layer_name in layers
            rows = await legacy_attachments_for(db, image_id)
            saved_paths = [(row.shp_path, row.dbf_path, row.prj_path) for row in rows]
            assert saved_paths == ([tuple(str(path) for path in old_assets[1:])] if had_boundary else [])
        await recovery.recover_cleanup_operations(sessions)
        await recovery.recover_cleanup_operations(sessions)
        assert not list(journals.glob("*.json"))
        assert set(boundaries.iterdir()) == set(old_assets[1:])
        assert all(path.read_bytes() == b"original boundary" for path in old_assets[1:])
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
                        db, user_id, upload_id, "river", RESOLUTION, lambda: date(2026, 1, 1), "satellite", "tif", "3206",
                    )

        request = asyncio.create_task(insert_then_rollback())
        try:
            await asyncio.wait_for(in_commit.wait(), timeout=5)
            directory = upload_sessions.session_dir(upload_id)
            expired = time.time() - upload_sessions.UPLOAD_TTL_SECONDS - 10
            for name in (upload_sessions.SESSION_META_FILE, upload_sessions.COMPLETE_LOCK_FILE):
                os.utime(directory / name, (expired, expired))
            await upload_sessions.cleanup_expired_tmp_uploads(sessions)
            assert directory.is_dir()
            await asyncio.wait_for(recovery.recover_cleanup_operations(sessions), timeout=5)
            assert list(images.glob("*.tif"))
            assert not list(boundaries.iterdir())
            assert not layers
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
        assert not list(boundaries.iterdir())
        assert not layers

        await recovery.recover_cleanup_operations(sessions)
        await recovery.recover_cleanup_operations(sessions)
        assert not list(images.glob("*.tif"))
        assert not list(boundaries.iterdir())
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
            await add_legacy_attachment(db, image_id, shp_path=str(shp), dbf_path=str(dbf), prj_path=str(prj))
            db.add(Image(user_id=user_id, image_name="shared", img_path=str(assets[0]), layer_name="original-layer"))

        unused = images / "legacy-unused.tif"
        unused.write_bytes(b"superseded")
        unreferenced_boundary = boundaries / "unreferenced.shp"
        unreferenced_boundary.write_bytes(b"legacy boundary queued for cleanup")
        layers.update(("legacy-unused-layer", "legacy-delayed-layer"))
        journals.mkdir()
        operation_id = "a" * 32
        # Version before this fix could write compensation for a successful commit.
        (journals / f"{operation_id}.json").write_text(json.dumps({
            "operation_id": operation_id, "status": "cleanup_pending", "kind": "compensation",
            "user_id": user_id, "image_ids": [], "image_paths": [str(assets[0])],
            "boundary_paths": [str(shp), str(unreferenced_boundary)],
            "layer_names": ["original-layer", "legacy-delayed-layer"],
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
        assert unreferenced_boundary.read_bytes() == b"legacy boundary queued for cleanup"
        assert not list(journals.glob("*.json"))
        assert not (upload_sessions.session_dir(upload_id) / upload_sessions.COMPLETE_LOCK_FILE).exists()

    asyncio.run(exercise())


def test_legacy_session_recovers_without_touching_boundary_files_outside_shapefile_root(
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
        assert upload_sessions.load_session(upload_id)["status"] == "uploading"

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
        upload_sessions.save_upload_chunk(user_id, upload_id, 0, BytesIO(b"x"))
        metadata = upload_sessions.session_dir(upload_id) / upload_sessions.SESSION_META_FILE
        assert upload_sessions.load_session(upload_id)["updated_at"] == recorded_at
        assert metadata.stat().st_mtime_ns > uploaded.stat().st_mtime_ns

        await recovery.recover_cleanup_operations(sessions)

        assert uploaded.read_bytes() == b"replacement"
        assert boundary.read_bytes() == b"original upload"
        assert upload_sessions.load_session(upload_id)["status"] == "uploading"

    asyncio.run(exercise())


def test_rewritten_legacy_upload_cleans_old_tiff_and_retains_old_boundary(account_database, image_storage):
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

    asyncio.run(exercise())


@pytest.mark.parametrize("failure", ["metadata", "commit"])
def test_edit_failure_before_commit_compensates_only_uncommitted_assets(
    account_database, image_storage, monkeypatch, failure,
):
    client, _, _, sessions = account_database
    headers = authorization(login(client, VERIFIED_PHONE))

    async def exercise():
        images, boundaries, journals, layers = image_storage
        user_id = await _owner(sessions)
        image_id, original_assets = await _prepare_image(sessions, user_id, image_storage)
        upload_id, storage_id = await _upload_replacement(sessions, user_id, image_id)

        async def fail_metadata(*_args, **_kwargs):
            raise OSError("metadata write interrupted")

        async def fail_commit():
            raise OSError("commit interrupted before sending")

        async with sessions() as db:
            if failure == "metadata":
                monkeypatch.setattr(lifecycle, "remember_preferences", fail_metadata)
            else:
                monkeypatch.setattr(db, "commit", fail_commit)
            with pytest.raises(OSError, match="metadata write interrupted|commit interrupted before sending"):
                await lifecycle.edit_image(
                    db, user_id, image_id, upload_id, None, None, lambda: None, None,
                    None, "NT-ROLLBACK", token_version=0,
                )
        if failure == "commit":
            assert upload_sessions.load_session(storage_id)["status"] == "completing"
            await recovery.recover_cleanup_operations(sessions)
        async with sessions() as db:
            image = await crud_images.get_image_by_id(db, image_id, user_id)
            assert image is not None
            assert image.img_path == str(original_assets[0])
            assert image.region_code == "3206"
        assert list(images.glob("*.tif")) == original_assets[:1]
        assert set(boundaries.rglob("*")) == set(original_assets[1:])
        assert layers == {"original-layer"}
        assert not list(journals.glob("*.json"))
        assert upload_sessions.load_session(storage_id)["status"] == "uploading"

    asyncio.run(exercise())
    response = client.get("/api/images/suggestions", headers=headers, params={"field": "regionCode", "q": "NT-ROLLBACK"})
    assert response.status_code == 200
    assert response.json()["data"]["items"] == []


@pytest.mark.parametrize("operation", ["create", "edit"])
def test_superseded_upload_cannot_reapply_an_older_tiff(
    account_database, image_storage, monkeypatch, operation,
):
    _, _, _, sessions = account_database

    async def exercise():
        images, boundaries, _, layers = image_storage
        user_id = await _owner(sessions)
        image_id = None
        original_boundaries = []
        if operation == "edit":
            image_id, original_assets = await _prepare_image(sessions, user_id, image_storage)
            original_boundaries = original_assets[1:]
            upload_id, storage_id = await _upload_replacement(sessions, user_id, image_id)
        else:
            storage_id = upload_id = await _upload(user_id)

        async def complete_first_upload(db):
            if operation == "create":
                return await lifecycle.create_image(
                    db, user_id, upload_id, "river", RESOLUTION, lambda: date(2026, 1, 1), "satellite", "tif", "3206",
                )
            assert image_id is not None
            return await lifecycle.edit_image(
                db, user_id, image_id, upload_id, None, None, lambda: None, None,
                None, None, token_version=0,
            )

        async with sessions() as db:
            _lose_confirmation(monkeypatch, db)
            with pytest.raises(OSError, match="commit confirmation lost"):
                await complete_first_upload(db)

        first_result = upload_sessions.load_session(storage_id)
        image_id = first_result["result_image_id"]
        replacement_upload, _ = await _upload_replacement(sessions, user_id, image_id)
        async with sessions() as db:
            current = await lifecycle.edit_image(
                db, user_id, image_id, replacement_upload, None, None, lambda: None, None,
                None, None, token_version=0,
            )

        current = await _wait_for_layer(sessions, user_id, image_id)
        await recovery.recover_cleanup_operations(sessions)
        await recovery.recover_cleanup_operations(sessions)
        async with sessions() as db:
            with pytest.raises(WorkflowConflictError, match="未找到上次上传生成的影像记录|原影像版本已变更或删除"):
                await complete_first_upload(db)

        recovered = upload_sessions.load_session(storage_id)
        assert recovered["result_image_id"] == image_id
        assert recovered["tif_path"] == first_result["tif_path"]
        assert {str(path) for path in images.glob("*.tif")} == {current.img_path}
        assert set(boundaries.iterdir()) == set(original_boundaries)
        assert all(path.read_bytes() == b"original boundary" for path in original_boundaries)
        assert layers == {current.layer_name}

    asyncio.run(exercise())


def test_failed_tiff_write_retries_files_that_cannot_be_removed_immediately(
    account_database, image_storage, monkeypatch,
):
    _, _, _, sessions = account_database

    async def exercise():
        images, boundaries, journals, layers = image_storage
        user_id = await _owner(sessions)
        upload_id = await _upload(user_id)
        real_unlink = os.unlink

        def occupied(path, *args, **kwargs):
            asset = Path(path)
            if asset.parent == images and asset.suffix == ".tif":
                raise PermissionError("asset is in use")
            return real_unlink(path, *args, **kwargs)

        def unreadable_tiff(path):
            raise OSError("cannot read TIFF bounds")

        with monkeypatch.context() as fault:
            fault.setattr(os, "unlink", occupied)
            fault.setattr(lifecycle, "read_image_source", unreadable_tiff)
            async with sessions() as db:
                with pytest.raises(OSError, match="cannot read TIFF bounds"):
                    await lifecycle.create_image(
                        db, user_id, upload_id, "river", RESOLUTION, lambda: date(2026, 1, 1),
                        "satellite", "tif", "3206",
                    )
            assert list(journals.glob("*.json"))

        await recovery.recover_cleanup_operations(sessions)
        assert not list(journals.glob("*.json"))
        assert not list(images.iterdir())
        assert not list(boundaries.iterdir())
        assert not layers

    asyncio.run(exercise())
