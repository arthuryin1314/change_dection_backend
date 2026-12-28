import os
from contextlib import closing
import json
from pathlib import Path
import subprocess
import sys

import psycopg2
import pytest

from tests.support.boundaries import CREATE_LEGACY_ATTACHMENTS
from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


def test_fresh_database_uses_tiff_metadata_without_legacy_boundary_storage():
    dsn = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
    with closing(psycopg2.connect(dsn)) as connection, connection, connection.cursor() as cursor:
        # The PostgreSQL runner starts the real app and applies migrations before pytest.
        cursor.execute("SELECT to_regclass('boundary_files')")
        assert cursor.fetchone() == (None,)
        cursor.execute("""
            SELECT attname FROM pg_attribute
            WHERE attrelid = 'images'::regclass AND attname IN ('boundary', 'bbox') AND NOT attisdropped
        """)
        assert cursor.fetchall() == [("bbox",)]


@pytest.fixture
def legacy_copy(tmp_path, request):
    source = tmp_path / "uploads" / "shapefiles"
    source.mkdir(parents=True)
    for name, content in {
        "old.shp": b"archived shapefile", "old.dbf": b"archived attributes", "old.prj": b"archived projection",
        "original.tif": b"raster", "result.shp": b"vector result",
    }.items():
        (source / name).write_bytes(content)
    (tmp_path / "approved.txt").write_text("old.shp\nold.dbf\nold.prj\n", encoding="utf-8")
    dsn = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
    with closing(psycopg2.connect(dsn)) as connection, connection.cursor() as cursor:
        connection.autocommit = True
        definition = CREATE_LEGACY_ATTACHMENTS
        if getattr(request, "param", "NO ACTION") == "CASCADE":
            definition = definition.replace("REFERENCES images(id)", "REFERENCES images(id) ON DELETE CASCADE")
        cursor.execute(definition)
        cursor.execute("ALTER TABLE images ADD COLUMN boundary geometry(Polygon,4326)")
        cursor.execute("CREATE INDEX images_boundary_idx ON images USING gist (boundary)")
        cursor.execute("CREATE INDEX ix_boundary_files_id ON boundary_files (id)")
        cursor.execute("""
            INSERT INTO user_info (username, phone, password) VALUES ('archive-owner', '13900007076', 'fixture')
            RETURNING id
        """)
        user_id = cursor.fetchone()[0]
        cursor.execute("""
            INSERT INTO images (user_id, image_name, bbox, img_path, boundary)
            VALUES (%s, 'archived image', '[1,2,3,4]', %s,
                    ST_GeomFromText('POLYGON((1 2, 1 4, 3 4, 1 2))', 4326))
            RETURNING id
        """, (user_id, str(source / "original.tif")))
        image_id = cursor.fetchone()[0]
        cursor.execute("""
            INSERT INTO boundary_files (image_id, file_prefix, shp_path, dbf_path, prj_path)
            VALUES (%s, 'old', 'uploads/shapefiles/old.shp', 'uploads/shapefiles/old.dbf', 'uploads/shapefiles/old.prj')
            RETURNING id
        """, (image_id,))
        attachment_id = cursor.fetchone()[0]
        migration = Path(__file__).resolve().parents[2] / "migrations" / "022_align_column_nullability.sql"
        cursor.execute(migration.read_text(encoding="utf-8"))
        try:
            yield cursor, source, user_id, image_id, attachment_id
        finally:
            cursor.execute("DROP TABLE IF EXISTS boundary_files")
            cursor.execute("ALTER TABLE images DROP COLUMN IF EXISTS boundary")
            cursor.execute("DELETE FROM images WHERE id = %s", (image_id,))
            cursor.execute("DELETE FROM user_info WHERE id = %s", (user_id,))


def _retirement(tmp_path, verb, *options):
    script = Path(__file__).resolve().parents[2] / "scripts" / "retire_boundary_attachments.py"
    return subprocess.run(
        [sys.executable, "-X", "utf8", str(script), verb, "--archive", "recovery", *options],
        cwd=tmp_path, text=True, encoding="utf-8", capture_output=True, timeout=30,
    )


def _record(cursor, attachment_id):
    cursor.execute("""
        SELECT i.user_id, b.image_id, b.file_prefix, b.shp_path, b.dbf_path, b.prj_path,
               ST_AsEWKT(i.boundary), i.bbox
        FROM boundary_files b JOIN images i ON i.id = b.image_id WHERE b.id = %s
    """, (attachment_id,))
    return cursor.fetchone()


@pytest.mark.parametrize("legacy_copy", ["NO ACTION", "CASCADE"], indirect=True)
def test_verified_archive_retires_and_restores_only_approved_attachments(tmp_path, legacy_copy):
    cursor, source, user_id, image_id, attachment_id = legacy_copy
    expected_record = _record(cursor, attachment_id)
    cursor.execute("""
        SELECT pg_get_constraintdef(oid) FROM pg_constraint
        WHERE conrelid = 'boundary_files'::regclass AND contype = 'f'
    """)
    expected_fk = cursor.fetchone()
    outcome = _retirement(tmp_path, "archive", "--approved-paths", "approved.txt", "--include-boundary-geometries")
    assert outcome.returncode == 0, outcome.stderr
    manifest = json.loads((tmp_path / "recovery" / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["attachments"][0]["image_id"] == image_id
    assert manifest["attachments"][0]["user_id"] == user_id
    assert set(manifest["files"]) == {"old.shp", "old.dbf", "old.prj"}
    outcome = _retirement(tmp_path, "retire")
    assert outcome.returncode == 0, outcome.stderr
    cursor.execute("SELECT to_regclass('boundary_files'), bbox FROM images WHERE id = %s", (image_id,))
    assert cursor.fetchone() == (None, [1, 2, 3, 4])
    assert {path.name for path in source.iterdir()} == {"original.tif", "result.shp"}
    assert (source / "result.shp").read_bytes() == b"vector result"
    outcome = _retirement(tmp_path, "restore")
    assert outcome.returncode == 0, outcome.stderr
    assert _record(cursor, attachment_id) == expected_record
    assert (source / "old.shp").read_bytes() == b"archived shapefile"
    assert (source / "old.dbf").read_bytes() == b"archived attributes"
    assert (source / "old.prj").read_bytes() == b"archived projection"
    cursor.execute("SELECT to_regclass('images_boundary_idx'), to_regclass('ix_boundary_files_id')")
    assert cursor.fetchone() == ("images_boundary_idx", "ix_boundary_files_id")
    cursor.execute("""
        SELECT pg_get_constraintdef(oid) FROM pg_constraint
        WHERE conrelid = 'boundary_files'::regclass AND contype = 'f'
    """)
    assert cursor.fetchone() == expected_fk


@pytest.mark.parametrize("fault, message", [
    ("missing-original", "缺失"),
    ("missing-archive", "old.prj"),
    ("shared", "共用"),
    ("pending-cleanup", "日志未结"),
    ("pending-upload", "日志未结"),
    ("incomplete-row", "缺失三件套路径"),
    ("conflicting-index", "人工核实"),
])
def test_incomplete_verification_keeps_the_legacy_structure_and_surviving_files(
    tmp_path, legacy_copy, fault, message,
):
    cursor, source, user_id, image_id, attachment_id = legacy_copy
    expected_record = _record(cursor, attachment_id)
    if fault == "conflicting-index":
        cursor.execute("CREATE INDEX boundary_compound ON images USING gist (boundary, boundary)")
    if fault == "shared":
        cursor.execute("""
            INSERT INTO boundary_files (image_id, shp_path) VALUES (%s, %s)
        """, (image_id, str(source / "old.shp")))
    if fault == "incomplete-row":
        cursor.execute("INSERT INTO boundary_files (image_id, file_prefix) VALUES (%s, 'unknown')", (image_id,))
    outcome = _retirement(tmp_path, "archive", "--approved-paths", "approved.txt", "--include-boundary-geometries")
    failed_before_retire = {"conflicting-index", "shared", "incomplete-row"}
    if fault not in failed_before_retire:
        assert outcome.returncode == 0, outcome.stderr
    if fault == "missing-original":
        (source / "old.prj").unlink()
    if fault == "missing-archive":
        (tmp_path / "recovery" / "files" / "old.prj").unlink()
    if fault == "pending-cleanup":
        journal = tmp_path / "uploads" / "operations"
        journal.mkdir()
        (journal / "pending.json").write_text(json.dumps({
            "kind": "image_delete", "status": "cleanup_pending", "user_id": user_id, "image_ids": [image_id],
        }), encoding="utf-8")
    if fault == "pending-upload":
        session = tmp_path / "uploads" / "tmp" / "a01"
        session.mkdir(parents=True)
        (session / "session.json").write_text(json.dumps({
            "status": "completed", "user_id": user_id, "result_image_id": image_id, "old_layer_name": "old-layer",
        }), encoding="utf-8")
    if fault not in failed_before_retire:
        outcome = _retirement(tmp_path, "retire")
    assert outcome.returncode == 1
    assert message in outcome.stderr
    assert _record(cursor, attachment_id) == expected_record
    assert (source / "old.shp").read_bytes() == b"archived shapefile"
    assert (source / "old.dbf").read_bytes() == b"archived attributes"
    assert (source / "original.tif").read_bytes() == b"raster"
    assert (source / "result.shp").read_bytes() == b"vector result"


def test_empty_upgraded_copy_retires_structure_and_restores_empty_structure(tmp_path, legacy_copy):
    cursor, source, _, image_id, attachment_id = legacy_copy
    cursor.execute("DELETE FROM boundary_files WHERE id = %s", (attachment_id,))
    cursor.execute("UPDATE images SET boundary = NULL WHERE id = %s", (image_id,))
    (tmp_path / "approved.txt").write_text("", encoding="utf-8")
    original_files = set(source.iterdir())
    for command in ("archive", "retire", "restore"):
        options = ("--approved-paths", "approved.txt") if command == "archive" else ()
        outcome = _retirement(tmp_path, command, *options)
        assert outcome.returncode == 0, outcome.stderr
    assert set(source.iterdir()) == original_files
    cursor.execute("SELECT count(*) FROM boundary_files")
    assert cursor.fetchone() == (0,)


def test_manual_cleanup_requires_empty_storage_and_preserves_image_metadata(legacy_copy):
    cursor, _, owner, image_id, attachment_id = legacy_copy
    path = Path(__file__).resolve().parents[2] / "migrations/manual/retire_empty_boundary_storage.sql"
    migration = path.read_text(encoding="utf-8")
    original = _record(cursor, attachment_id)
    with pytest.raises(psycopg2.errors.RaiseException, match="boundary_files"):
        cursor.execute(migration)
    cursor.execute("ROLLBACK")
    assert _record(cursor, attachment_id) == original

    cursor.execute("DELETE FROM boundary_files WHERE id = %s", (attachment_id,))
    with pytest.raises(psycopg2.errors.RaiseException, match=r"images\.boundary"):
        cursor.execute(migration)
    cursor.execute("ROLLBACK")
    cursor.execute("SELECT to_regclass('boundary_files'), ST_AsEWKT(boundary) FROM images WHERE id = %s", (image_id,))
    assert cursor.fetchone() == ("boundary_files", original[-2])

    cursor.execute("UPDATE images SET boundary = NULL WHERE id = %s", (image_id,))
    cursor.execute("CREATE INDEX keep_boundary ON images USING gist (boundary, boundary)")
    with pytest.raises(psycopg2.errors.RaiseException, match="未核实的依赖"):
        cursor.execute(migration)
    cursor.execute("ROLLBACK")
    cursor.execute("DROP INDEX keep_boundary")
    cursor.execute(migration)
    cursor.execute(migration)
    cursor.execute("""
        SELECT user_id, bbox, to_regclass('boundary_files'), to_regclass('boundary_files_id_seq'),
               to_regclass('images_boundary_idx'), to_jsonb(images) ? 'boundary'
        FROM images WHERE id = %s
    """, (image_id,))
    assert cursor.fetchone() == (owner, [1, 2, 3, 4], None, None, None, False)


def test_incomplete_manifest_cannot_restore_dangling_attachment_associations(tmp_path, legacy_copy):
    cursor, source, _, _, _ = legacy_copy
    outcome = _retirement(tmp_path, "archive", "--approved-paths", "approved.txt", "--include-boundary-geometries")
    assert outcome.returncode == 0, outcome.stderr
    outcome = _retirement(tmp_path, "retire")
    assert outcome.returncode == 0, outcome.stderr
    path = tmp_path / "recovery" / "manifest.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    del manifest["files"]["old.prj"]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    outcome = _retirement(tmp_path, "restore")
    assert outcome.returncode == 1
    assert "文件映射" in outcome.stderr
    cursor.execute("SELECT to_regclass('boundary_files')")
    assert cursor.fetchone() == (None,)
    assert not (source / "old.shp").exists()
