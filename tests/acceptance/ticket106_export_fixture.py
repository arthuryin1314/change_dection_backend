"""Isolated service for #106 report and vector checks with known raster inputs."""

import argparse
import asyncio
from contextlib import closing, nullcontext
from datetime import date
import os
from pathlib import Path
from unittest.mock import patch

from dotenv import dotenv_values
import numpy as np
import rasterio
from rasterio.transform import from_origin
from rasterio.warp import reproject, transform_bounds

from tests.acceptance import ticket99_pdf_fixture as pdf_fixture
from tests.benchmark.server import __main__ as benchmark, fixtures
from tests.support.postgres import postgres_url, require_isolated_postgres, verify_postgres_connection


CRS = "EPSG:4528"
GRID = from_origin(40_500_000, 3_550_000, 7, 3)
SIZE = 64


def write_sample(path, case):
    row, col = np.indices((SIZE, SIZE))
    grid = GRID
    if case == "after":
        grid = GRID * rasterio.Affine.translation(13, 5)
        values = (col // 5 + 2 * (row // 6)) % 6
        invalid = (row < 2) | ((row >= 11) & (row < 17) & (col >= 20) & (col < 24))
    else:
        values = (col // 7 + row // 9) % 6
        invalid = ((row < 12) & (col < 24)) | ((row >= 34) & (col >= 39) & (col < 42))
        if case == "disjoint":
            grid = GRID * rasterio.Affine.translation(2 * SIZE, 0)
        if case == "invalid_overlap":
            invalid = ~invalid
    encoded = np.where(invalid, 0, 1 + values * 42).astype("uint8")
    channels = np.stack([encoded, encoded, np.where(invalid, 0, 11 if case == "zero" else 10)])
    with rasterio.open(path, "w", driver="GTiff", count=3, dtype="uint8", width=SIZE, height=SIZE,
                       crs=CRS, transform=grid, nodata=0) as raster:
        raster.write(channels)
        return list(transform_bounds(CRS, "EPSG:4326", *raster.bounds))


class KnownContainer(fixtures.SyntheticContainer):
    """Use known class labels at the container boundary, with real downstream processing."""

    def validate(self, manifest, image_digest, workspace, name, *, source_paths=None, **options):
        if source_paths is None:
            return super().validate(manifest, image_digest, workspace, name, **options)
        first_path, second_path = source_paths
        from model_worker.runtime import RuntimeFailure
        from rs_runner.alignment import ALIGNMENT_FAILURES, NoSpatialOverlapError, check_overlap

        with rasterio.open(first_path) as first, rasterio.open(second_path) as second:
            try:
                check_overlap(first, second)
            except NoSpatialOverlapError as error:
                _, code, message = ALIGNMENT_FAILURES[NoSpatialOverlapError]
                raise RuntimeFailure(code, message) from error
            before = first.read(1)
            after = np.zeros_like(before)
            reproject(second.read(1), after, src_transform=second.transform, src_crs=second.crs,
                      src_nodata=0, dst_transform=first.transform, dst_crs=first.crs, dst_nodata=0)
            valid = (before > 0) & (after > 0)
            values = np.where(valid, before != after, 255).astype("uint8")
            output = workspace / "output"
            output.mkdir()
            with rasterio.open(output / "mask.tif", "w", **dict(first.profile, count=1, nodata=255)) as target:
                target.write(values, 1)
            return {"shape": list(first.shape), "crs": str(first.crs), "transform": list(first.transform)[:6],
                    "valid_pixels": int(valid.sum()), "histogram": {
                        str(code): int((values == code).sum()) for code in (0, 1) if (values == code).any()
                    }}, "known-fixture"


async def seed_accounts(sessions, store, count, scratch, images):
    from models.images import Image

    accounts = await fixtures.seed_accounts(sessions, store, count, scratch, images)
    owner = accounts[0]
    async with sessions.begin() as db:
        assert db.bind.url == require_isolated_postgres(os.environ)
        for case in ("before", "after"):
            row = await db.get(Image, owner[case + "ImageId"])
            row.bbox = write_sample(Path(row.img_path), case)
            row.resolution = 7
        for case in ("zero", "disjoint", "invalid_overlap"):
            path = Path(row.img_path).with_name(f"G6-{case}.tif")
            image = Image(user_id=owner["id"], image_name=f"G6-{case}", img_path=str(path),
                          bbox=write_sample(path, case), capture_date=date(2025, 3, 1), image_type="RGB",
                          resolution=7, satellite="G6 known raster")
            db.add(image)
            await db.flush()
            owner[case + "ImageId"] = image.id
    return accounts


async def seed_results(*args):
    with patch.object(pdf_fixture, "seed_a1_accounts", seed_accounts), \
            patch.object(pdf_fixture, "BinaryContainers", KnownContainer):
        return await pdf_fixture.seed_results(*args)


async def run_worker(sessions, worker, directory):
    while not (directory / "stop").exists():
        if not await worker.run_once():
            await asyncio.sleep(0.05)


async def serve(directory, scratch, listener, events, args, _fixture=None):
    require_isolated_postgres(os.environ)
    os.environ.update(PDF_EXPORT_DIR=str(scratch / "pdf"), VECTOR_EXPORT_DIR=str(scratch / "vector"),
                      CHANGE_ZIP_EXPORT_DIR=str(scratch / "zip"), NO_PROXY="localhost,127.0.0.1")
    fixture = benchmark.ServerFixture(seed_results, KnownContainer, run_worker, lambda *_: nullcontext(), True,
                                      "known-class-labels-at-container-boundary")
    await start_benchmark(directory, scratch, listener, events, args, fixture)


start_benchmark = benchmark._serve


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=("serve", "check"))
    parser.add_argument("directory", type=Path)
    args = parser.parse_args()
    directory = args.directory.resolve()
    workspace = benchmark.ROOT.parent / ".ticket106" / "exports"
    if workspace not in directory.parents:
        parser.error("Choose a run directory under .ticket106/exports")
    environment = {**dotenv_values(benchmark.ROOT / ".env", interpolate=False), **os.environ}
    configured = postgres_url(environment.get("DATABASE_URL") or "", environment)
    if configured.host not in ("localhost", "127.0.0.1", "::1"):
        parser.error("The #106 fixture requires a local PostgreSQL service")
    configured = configured.set(host="127.0.0.1", port=configured.port or 5432)
    with closing(benchmark._connect(configured.set(database="postgres"))) as admin:
        admin.autocommit = True
        verify_postgres_connection(admin, "postgres")
        if args.command == "check":
            benchmark._check_cleanup(directory, admin)
        else:
            args.port, args.scenario, args.timing, args.accounts, args.upload_bytes = 0, "small", "off", 2, None
            benchmark._serve = serve
            benchmark._serve_run(directory, args, admin, configured)


if __name__ == "__main__":
    main()
