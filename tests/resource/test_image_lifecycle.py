import asyncio
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from crud.image import records as crud_images
from services.image import lifecycle, upload_sessions
from services.image.errors import WorkflowConflictError
from services.resource import cleanup, recovery


def test_importing_image_and_resource_services_needs_no_database_or_uploads(tmp_path):
    env = {**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])}
    env.pop("DATABASE_URL", None)
    result = subprocess.run(
        [sys.executable, "-c", "from services.image import lifecycle; from services.resource import recovery"],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
    )

    assert result.returncode == 0, result.stderr
    assert not (tmp_path / "uploads").exists()


def test_conflicting_asset_lock_leaves_no_cleanup_record(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    db = SimpleNamespace(scalar=AsyncMock(return_value=False))

    with pytest.raises(WorkflowConflictError, match="影像资产正在处理"):
        asyncio.run(cleanup.prepare_locked_cleanup(db, "image_delete", 7, [1], [], [], [], []))

    assert not (tmp_path / "uploads" / "operations").exists()


class FakeDatabase:
    def __init__(self):
        self.committed = False
        self.pending_image_deletion = False

    async def commit(self):
        self.committed = True

    async def scalar(self, statement):
        return True


class FakeImageRepository:
    def __init__(self, image, bulk_deletion, *, retained_paths=()):
        self.image = image
        self.retained_paths = set(retained_paths)
        self.bulk_deletion = bulk_deletion

    async def get_image_by_id(self, db, image_id, user_id, *, lock=False):
        if image_id == self.image.id and user_id == self.image.user_id:
            return self.image
        return None

    async def delete_image(self, db, image):
        assert image is self.image
        db.pending_image_deletion = True

    async def delete_images_by_user_with_files(self, db, user_id):
        db.pending_image_deletion = True
        return self.bulk_deletion

    async def referenced_assets(self, db, paths, layers):
        if db.committed and db.pending_image_deletion:
            return paths.intersection(self.retained_paths), set()
        return paths.intersection(self.bulk_deletion["img_paths"] + self.bulk_deletion["boundary_paths"]), (
            layers.intersection(self.bulk_deletion["layer_names"])
        )


class FakeGeoServer:
    def __init__(self, db):
        self.db = db
        self.available = True
        self.deleted_layers = set()

    async def delete_layer(self, layer_name):
        assert self.db.committed
        if not self.available:
            raise RuntimeError("GeoServer unavailable")
        self.deleted_layers.add(layer_name)


class FakeSessionContext:
    def __init__(self, db):
        self.db = db

    async def __aenter__(self):
        return self.db

    async def __aexit__(self, exc_type, exc, traceback):
        return False


def _asset_environment(tmp_path):
    upload_root = tmp_path / "uploads"
    image_dir = upload_root / "images"
    boundary_dir = upload_root / "shapefiles"
    image_dir.mkdir(parents=True)
    boundary_dir.mkdir(parents=True)

    paths = {
        "tif": image_dir / "river.tif",
        "shp": boundary_dir / "river.shp",
        "dbf": boundary_dir / "river.dbf",
        "prj": boundary_dir / "river.prj",
    }
    for path in paths.values():
        path.write_bytes(b"asset")

    boundary = SimpleNamespace(
        id=1,
        shp_path=str(paths["shp"]),
        dbf_path=str(paths["dbf"]),
        prj_path=str(paths["prj"]),
    )
    image = SimpleNamespace(
        id=1,
        user_id=7,
        img_path=str(paths["tif"]),
        layer_name="river-layer",
        boundary_files=[boundary],
    )
    boundary_paths = [
        str(paths["shp"]),
        str(paths["dbf"]),
        str(paths["prj"]),
    ]
    bulk_deletion = {
        "deleted_count": 1,
        "image_ids": [image.id],
        "img_paths": [image.img_path],
        "boundary_paths": boundary_paths,
        "layer_names": [image.layer_name],
    }
    return paths, image, bulk_deletion


def _install_system_seams(monkeypatch, repository, geoserver):
    monkeypatch.setattr(crud_images, "get_image_by_id", repository.get_image_by_id)
    monkeypatch.setattr(crud_images, "delete_image", repository.delete_image)
    monkeypatch.setattr(crud_images, "delete_images_by_user_with_files", repository.delete_images_by_user_with_files)
    monkeypatch.setattr(crud_images, "referenced_assets", repository.referenced_assets)
    monkeypatch.setattr(cleanup, "delete_geotiff_layer", geoserver.delete_layer)


def test_delete_image_cleans_all_assets_after_database_commit(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    paths, image, bulk_deletion = _asset_environment(tmp_path)
    other_path = paths["shp"].with_name("other.shp")
    shared_path = paths["dbf"].with_name("shared.dbf")
    other_path.write_bytes(b"other boundary")
    shared_path.write_bytes(b"shared boundary")
    image.boundary_files.append(SimpleNamespace(
        id=2, shp_path=str(other_path), dbf_path=str(shared_path), prj_path=None,
    ))
    db = FakeDatabase()
    repository = FakeImageRepository(image, bulk_deletion, retained_paths=[str(shared_path)])
    geoserver = FakeGeoServer(db)
    _install_system_seams(monkeypatch, repository, geoserver)

    real_unlink = Path.unlink

    def unlink_after_commit(path, missing_ok=False):
        if path.exists():
            assert db.committed
        return real_unlink(path, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "unlink", unlink_after_commit)

    result = asyncio.run(lifecycle.delete_image(db, 7, image.id))

    assert result is True
    assert db.committed
    assert not paths["tif"].exists()
    assert not paths["shp"].exists()
    assert not paths["dbf"].exists()
    assert not paths["prj"].exists()
    assert not other_path.exists()
    assert shared_path.read_bytes() == b"shared boundary"
    assert geoserver.deleted_layers == {image.layer_name}


def test_cleanup_failure_is_successfully_retryable(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    paths, image, bulk_deletion = _asset_environment(tmp_path)
    db = FakeDatabase()
    repository = FakeImageRepository(image, bulk_deletion)
    geoserver = FakeGeoServer(db)
    _install_system_seams(monkeypatch, repository, geoserver)

    prepared = asyncio.run(lifecycle.prepare_user_image_deletion(db, image.user_id))
    asyncio.run(db.commit())
    geoserver.available = False

    first_attempt = asyncio.run(cleanup.finish_cleanup(prepared.operation_id))

    assert first_attempt is False
    assert db.committed

    geoserver.available = True
    second_attempt = asyncio.run(cleanup.finish_cleanup(prepared.operation_id))

    assert second_attempt is True
    assert not paths["tif"].exists()
    assert not paths["shp"].exists()
    assert not paths["dbf"].exists()
    assert not paths["prj"].exists()
    assert geoserver.deleted_layers == {image.layer_name}


def test_prepare_user_image_deletion_does_not_clean_external_assets(
    monkeypatch,
    tmp_path,
):
    monkeypatch.chdir(tmp_path)
    paths, image, bulk_deletion = _asset_environment(tmp_path)
    db = FakeDatabase()
    repository = FakeImageRepository(image, bulk_deletion)
    geoserver = FakeGeoServer(db)
    _install_system_seams(monkeypatch, repository, geoserver)

    result = asyncio.run(lifecycle.prepare_user_image_deletion(db, image.user_id))

    assert result.deleted_count == 1
    assert isinstance(result.operation_id, str)
    assert result.operation_id
    assert paths["tif"].exists()
    assert paths["shp"].exists()
    assert paths["dbf"].exists()
    assert paths["prj"].exists()
    assert geoserver.deleted_layers == set()


def test_delete_image_rejects_assets_outside_upload_root(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    paths, image, bulk_deletion = _asset_environment(tmp_path)
    outside_path = tmp_path / "outside" / "secret.tif"
    outside_path.parent.mkdir()
    outside_path.write_bytes(b"secret")
    image.img_path = str(outside_path)

    db = FakeDatabase()
    repository = FakeImageRepository(image, bulk_deletion)
    geoserver = FakeGeoServer(db)
    _install_system_seams(monkeypatch, repository, geoserver)

    with pytest.raises(ValueError):
        asyncio.run(lifecycle.delete_image(db, image.user_id, image.id))

    assert outside_path.exists()
    assert paths["shp"].exists()
    assert not db.committed
    assert not db.pending_image_deletion
    assert geoserver.deleted_layers == set()


def test_recovery_removes_uncommitted_boundary_replacement(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "uploads" / "tmp")
    paths, image, bulk_deletion = _asset_environment(tmp_path)
    new_dir = tmp_path / "uploads" / "shapefiles" / "new-boundary"
    new_dir.mkdir()
    new_paths = []
    for suffix in ("shp", "dbf", "prj"):
        path = new_dir / f"boundary.{suffix}"
        path.write_bytes(b"new")
        new_paths.append(str(path))

    repository = FakeImageRepository(image, bulk_deletion)
    monkeypatch.setattr(crud_images, "referenced_assets", repository.referenced_assets)
    operation_id = cleanup.prepare_cleanup(
        "replacement",
        image.user_id,
        [image.id],
        [],
        [str(paths["shp"]), str(paths["dbf"]), str(paths["prj"])],
        [],
        new_paths,
    )

    asyncio.run(recovery.recover_cleanup_operations(
        lambda: FakeSessionContext(FakeDatabase())
    ))

    assert all(paths[suffix].exists() for suffix in ("shp", "dbf", "prj"))
    assert not new_dir.exists()
    assert not cleanup._operation_path(operation_id).exists()


def test_completed_edit_retries_old_layer_cleanup(monkeypatch, tmp_path):
    monkeypatch.chdir(tmp_path)
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "uploads" / "tmp")
    _, image, bulk_deletion = _asset_environment(tmp_path)
    db = FakeDatabase()
    db.committed = True
    geoserver = FakeGeoServer(db)
    repository = FakeImageRepository(image, bulk_deletion)
    _install_system_seams(monkeypatch, repository, geoserver)

    session = upload_sessions.begin_upload_session(
        7,
        file_name="river.tif",
        file_size=4,
        chunk_size=4,
        total_chunks=1,
        file_hash="e2fc714c4727ee9395f324cd2e7f331f",
    )
    upload_id = session["upload_id"]
    meta = upload_sessions.load_session(upload_id)
    meta.update(
        status="completed",
        operation="edit:1",
        result_image_id=1,
        old_layer_name="old-river-layer",
    )
    upload_sessions.save_session(upload_id, meta)

    geoserver.available = False
    asyncio.run(recovery.recover_cleanup_operations(lambda: FakeSessionContext(db)))
    assert upload_sessions.load_session(upload_id)["old_layer_name"] == "old-river-layer"

    geoserver.available = True
    asyncio.run(recovery.recover_cleanup_operations(lambda: FakeSessionContext(db)))
    assert "old_layer_name" not in upload_sessions.load_session(upload_id)
    assert geoserver.deleted_layers == {"old-river-layer"}
