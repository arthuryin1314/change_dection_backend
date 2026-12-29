import os
from contextlib import closing
from decimal import Decimal
from pathlib import Path

import psycopg2
import pytest

from tests.support.postgres import POSTGRES_MARKS


pytestmark = POSTGRES_MARKS


def test_image_metadata_migration_preserves_legacy_reads_and_refuses_lossy_rollback():
    migrations = Path(__file__).resolve().parents[2] / "migrations"
    migration = "032_image_resolution_and_content.sql"
    upgrade = (migrations / migration).read_text(encoding="utf-8")
    downgrade = (migrations / "rollback" / migration).read_text(encoding="utf-8")
    database_url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
    with closing(psycopg2.connect(database_url)) as connection, connection.cursor() as cursor:
        connection.autocommit = True
        cursor.execute("""
            CREATE TEMP TABLE images (
                id INT PRIMARY KEY, image_name VARCHAR(255), region_code VARCHAR(20),
                resolution NUMERIC(10, 4), layer_name VARCHAR(255), wms_url TEXT, content_sha256 VARCHAR(64)
            );
            INSERT INTO images VALUES
                (1, '旧 图', 'NT&1', 0.8, NULL, NULL, repeat('a', 64)),
                (2, '未知', NULL, NULL, 'managed-layer', NULL, NULL);
        """)
        cursor.execute(upgrade)
        cursor.execute(upgrade)
        cursor.execute("""
            SELECT resolution_x, resolution_y, layer_name, legacy_layer_name, content_sha256, content_version
            FROM images ORDER BY id
        """)
        assert cursor.fetchall() == [
            (Decimal("0.8"), Decimal("0.8"), None, "NT&1_旧_图_1", "a" * 64, None),
            (None, None, "managed-layer", None, None, None),
        ]

        cursor.execute("UPDATE images SET image_name = '新 图', region_code = NULL WHERE id = 1")
        with pytest.raises(psycopg2.errors.RaiseException, match="无法定位的历史图层"):
            cursor.execute(downgrade)
        cursor.execute("ROLLBACK")
        cursor.execute("SELECT legacy_layer_name FROM images WHERE id = 1")
        assert cursor.fetchone() == ("NT&1_旧_图_1",)

        cursor.execute("UPDATE images SET resolution_y = 1.2 WHERE id = 1")
        with pytest.raises(psycopg2.errors.RaiseException, match="横纵分辨率不同"):
            cursor.execute(downgrade)
        cursor.execute("ROLLBACK")
        cursor.execute("SELECT resolution_x, resolution_y FROM images WHERE id = 1")
        assert cursor.fetchone() == (Decimal("0.8"), Decimal("1.2"))

        cursor.execute("UPDATE images SET image_name = '旧 图', region_code = 'NT&1', resolution_y = 0.8 WHERE id = 1")
        cursor.execute(downgrade)
        cursor.execute("SELECT resolution, to_jsonb(images) ? 'resolution_x' FROM images ORDER BY id")
        assert cursor.fetchall() == [(Decimal("0.8"), False), (None, False)]


def test_source_metadata_migration_leaves_existing_images_unknown():
    migrations = Path(__file__).resolve().parents[2] / "migrations"
    migration = "033_image_source_metadata.sql"
    upgrade = (migrations / migration).read_text(encoding="utf-8")
    downgrade = (migrations / "rollback" / migration).read_text(encoding="utf-8")
    database_url = os.environ["DATABASE_URL"].replace("postgresql+asyncpg://", "postgresql://", 1)
    with closing(psycopg2.connect(database_url)) as connection, connection.cursor() as cursor:
        connection.autocommit = True
        cursor.execute("""
            CREATE TEMP TABLE images (id INTEGER PRIMARY KEY, resolution_x NUMERIC, resolution_y NUMERIC);
            INSERT INTO images VALUES (1, 0.8, 1.2);
        """)
        cursor.execute(upgrade)
        cursor.execute("SELECT resolution_x, resolution_y, source_metadata IS NULL FROM images")
        assert cursor.fetchone() == (Decimal("0.8"), Decimal("1.2"), True)

        cursor.execute("""
            INSERT INTO images VALUES (2, 2.1, 3.2, '{"resolution_x":2.1234567,"resolution_y":3.2345678}');
        """)
        cursor.execute(upgrade)
        cursor.execute("SELECT source_metadata FROM images WHERE id = 2")
        assert cursor.fetchone() == ({"resolution_x": 2.1234567, "resolution_y": 3.2345678},)

        cursor.execute(downgrade)
        cursor.execute("SELECT to_jsonb(images) ? 'source_metadata' FROM images WHERE id = 2")
        assert cursor.fetchone() == (False,)
        cursor.execute(upgrade)
        cursor.execute("SELECT id, resolution_x, resolution_y, source_metadata IS NULL FROM images ORDER BY id")
        assert cursor.fetchall() == [
            (1, Decimal("0.8"), Decimal("1.2"), True),
            (2, Decimal("2.1"), Decimal("3.2"), True),
        ]
