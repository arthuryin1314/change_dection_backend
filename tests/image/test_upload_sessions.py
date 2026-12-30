import asyncio
from contextlib import asynccontextmanager
import json
import os
from io import BytesIO
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from services.image import upload_sessions


def test_begin_upload_creates_and_resumes_the_same_session(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")
    payload = {
        "file_name": "river.tif",
        "file_size": 8,
        "chunk_size": 4,
        "total_chunks": 2,
        "file_hash": "e8dc4081b13434b45189a720b77b6818",
    }

    first = upload_sessions.begin_upload_session(7, **payload)
    upload_sessions.save_upload_chunk(7, first["upload_id"], 0, BytesIO(b"abcd"))
    resumed = upload_sessions.begin_upload_session(7, **payload)

    assert resumed["upload_id"] == first["upload_id"]
    assert resumed["uploaded_chunks"] == [0]
    assert resumed["total_chunks"] == 2


def test_upload_scan_ignores_journals_under_non_session_names(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path)
    unknown_dir = tmp_path / "not-an-upload"
    unknown_dir.mkdir()
    (unknown_dir / "session.json").write_text(json.dumps({
        "status": "uploading", "user_id": 7, "file_name": "river.tif", "file_size": 8,
        "chunk_size": 4, "total_chunks": 2, "file_hash": "e8dc4081b13434b45189a720b77b6818",
    }), encoding="utf-8")

    session = upload_sessions.begin_upload_session(
        7, file_name="river.tif", file_size=8, chunk_size=4,
        total_chunks=2, file_hash="e8dc4081b13434b45189a720b77b6818",
    )

    assert list(upload_sessions.iter_upload_session_ids()) == [session["upload_id"]]
    assert unknown_dir.is_dir()


def test_save_upload_chunk_writes_the_part_and_reports_progress(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")

    session = upload_sessions.begin_upload_session(
        7,
        file_name="river.tif",
        file_size=8,
        chunk_size=4,
        total_chunks=2,
        file_hash="e8dc4081b13434b45189a720b77b6818",
    )

    result = upload_sessions.save_upload_chunk(7, session["upload_id"], 0, BytesIO(b"abcd"))

    assert result == {
        "upload_id": session["upload_id"],
        "uploaded_chunks": [0],
        "total_chunks": 2,
    }
    assert (
        upload_sessions.TMP_UPLOAD_DIR
        / session["upload_id"]
        / upload_sessions.CHUNKS_DIR_NAME
        / "0.part"
    ).read_bytes() == b"abcd"


def test_late_chunk_does_not_overwrite_pending_asset_cleanup(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")
    session = upload_sessions.begin_upload_session(
        7, file_name="river.tif", file_size=4, chunk_size=4, total_chunks=1,
        file_hash="e2fc714c4727ee9395f324cd2e7f331f",
    )
    upload_id = session["upload_id"]
    completing = {
        "status": "completing", "operation": "create", "result_image_id": 17,
        "tif_path": "uploads/images/river.tif", "boundary_dir": "uploads/shapefiles/river",
        "layer_name": "river-17",
    }

    class LateChunk(BytesIO):
        def read(self, size=-1):
            if self.tell() == 0:
                meta = upload_sessions.load_session(upload_id)
                upload_sessions.save_session(upload_id, {**meta, **completing})
            return super().read(size)

    result = upload_sessions.save_upload_chunk(7, upload_id, 0, LateChunk(b"abcd"))

    assert result["uploaded_chunks"] == [0]
    assert completing.items() <= upload_sessions.load_session(upload_id).items()


def test_a_late_chunk_cannot_publish_after_its_upload_session_is_removed(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")
    session = upload_sessions.begin_upload_session(
        7, file_name="river.tif", file_size=4, chunk_size=4, total_chunks=1,
        file_hash="e2fc714c4727ee9395f324cd2e7f331f",
    )
    upload_id = session["upload_id"]
    directory = upload_sessions.session_dir(upload_id)

    class ReclaimedChunk(BytesIO):
        def read(self, size=-1):
            if self.tell() == 0:
                (directory / upload_sessions.SESSION_META_FILE).unlink()
            return super().read(size)

    with pytest.raises(upload_sessions.WorkflowNotFoundError):
        upload_sessions.save_upload_chunk(7, upload_id, 0, ReclaimedChunk(b"abcd"))

    assert not list((directory / upload_sessions.CHUNKS_DIR_NAME).iterdir())


def test_save_upload_chunk_rejects_an_out_of_range_index(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")
    session = upload_sessions.begin_upload_session(
        7,
        file_name="river.tif",
        file_size=8,
        chunk_size=4,
        total_chunks=2,
        file_hash="e8dc4081b13434b45189a720b77b6818",
    )

    with pytest.raises(upload_sessions.WorkflowInputError) as index_error:
        upload_sessions.save_upload_chunk(7, session["upload_id"], 2, BytesIO(b"abcd"))

    assert index_error.value.data["field"] == "chunk_index"
    with pytest.raises(upload_sessions.WorkflowInputError) as size_error:
        upload_sessions.save_upload_chunk(7, session["upload_id"], 0, BytesIO(b"abc"))
    assert size_error.value.data["field"] == "chunk"


def test_cleanup_expired_tmp_uploads_removes_stale_sessions(tmp_path, monkeypatch):
    monkeypatch.setattr(upload_sessions, "TMP_UPLOAD_DIR", tmp_path / "tmp")
    session = upload_sessions.begin_upload_session(
        7,
        file_name="river.tif",
        file_size=4,
        chunk_size=4,
        total_chunks=1,
        file_hash="e2fc714c4727ee9395f324cd2e7f331f",
    )
    meta_file = (
        upload_sessions.TMP_UPLOAD_DIR
        / session["upload_id"]
        / upload_sessions.SESSION_META_FILE
    )
    lock_file = meta_file.parent / upload_sessions.COMPLETE_LOCK_FILE
    lock_file.write_text("", encoding="utf-8")
    stale_time = time.time() - upload_sessions.UPLOAD_TTL_SECONDS - 1
    os.utime(lock_file, (stale_time, stale_time))

    @asynccontextmanager
    async def session_factory():
        yield SimpleNamespace(scalar=AsyncMock(return_value=True))

    asyncio.run(upload_sessions.cleanup_expired_tmp_uploads(session_factory))

    assert meta_file.parent.exists()
    assert not lock_file.exists()

    stale_time = time.time() - upload_sessions.UPLOAD_TTL_SECONDS - 1
    os.utime(meta_file, (stale_time, stale_time))

    asyncio.run(upload_sessions.cleanup_expired_tmp_uploads(session_factory))

    assert not meta_file.parent.exists()
