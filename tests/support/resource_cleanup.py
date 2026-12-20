"""Exercise the resource recovery entry point from a fresh process and isolated PostgreSQL."""

import asyncio
import os
from pathlib import Path
import subprocess
import sys

from tests.support.postgres import require_isolated_postgres


def recover_in_fresh_process(root: Path, schema: str, *expected_layers: str) -> None:
    process = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "tests.support.resource_cleanup", schema, *expected_layers],
        cwd=root,
        env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])},
        capture_output=True, text=True, timeout=30,
    )
    assert process.returncode == 0, process.stderr


async def _recover(schema: str, expected_layers: list[str]) -> None:
    target = require_isolated_postgres(os.environ)

    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
    from services.image import storage, upload_sessions
    from services.resource import cleanup, recovery

    storage.IMAGE_DIR = Path("images").resolve()
    storage.SHAPEFILE_DIR = Path("shapefiles").resolve()
    upload_sessions.TMP_UPLOAD_DIR = Path("uploads")
    cleanup.OPERATION_DIR = Path("operations")
    deleted_layers: list[str] = []

    async def delete_layer(layer_name: str) -> None:
        deleted_layers.append(layer_name)

    cleanup.delete_geotiff_layer = delete_layer
    engine = create_async_engine(target, connect_args={"server_settings": {"search_path": f"{schema},public"}})
    try:
        for _ in range(2):
            await recovery.recover_cleanup_operations(async_sessionmaker(engine))
    finally:
        await engine.dispose()
    assert sorted(deleted_layers) == sorted(expected_layers)


if __name__ == "__main__":
    asyncio.run(_recover(sys.argv[1], sys.argv[2:]))
