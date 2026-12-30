"""Produce and verify the #75 geometry-controlled samples without running inference."""

from argparse import ArgumentParser
from datetime import datetime, timezone
from hashlib import sha256
import json
from pathlib import Path
import shutil

import numpy as np
import rasterio
from rasterio.crs import CRS
from rasterio.enums import MaskFlags
from rasterio.features import rasterize
from rasterio.transform import from_origin


REFERENCE = Path(__file__).resolve().parents[1] / "fixtures" / "ticket75" / "reference.geojson"
IMAGE_NAMES = ("前期红色", "后期蓝色", "后期绿色")
RESULTS = {"changed": "binary-changed.tif", "zero": "binary-zero.tif"}
MODEL_NAME = "#75 受控验收样例"
PIXEL_SIZE_M = 100


def load_reference():
    document = json.loads(REFERENCE.read_text(encoding="utf-8"))
    return document["crs"]["properties"]["name"], {
        feature["properties"]["role"]: feature["geometry"] for feature in document["features"]
    }


def rect_bounds(ring):
    x, y = zip(*ring)
    return min(x), min(y), max(x), max(y)


def rect_area(ring):
    xmin, ymin, xmax, ymax = rect_bounds(ring)
    return (xmax - xmin) * (ymax - ymin)


def reference_areas(geometries):
    shell, hole = geometries["common_valid"]["coordinates"]
    change, = geometries["change"]["coordinates"]
    valid_area = rect_area(shell) - rect_area(hole)
    changed_area = rect_area(change)
    return {"valid_area_m2": valid_area, "changed_area_m2": changed_area, "change_ratio": changed_area / valid_area}


def grid_for(geometry):
    left, bottom, right, top = rect_bounds(geometry["coordinates"][0])
    return ((top - bottom) // PIXEL_SIZE_M, (right - left) // PIXEL_SIZE_M,
            from_origin(left, top, PIXEL_SIZE_M, PIXEL_SIZE_M))


def prepare(directory, *, rebuild):
    directory.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(REFERENCE, directory / REFERENCE.name)
    crs, geometries = load_reference()
    for name, footprint, color in zip(IMAGE_NAMES, ("before", "after", "after"), ((190, 25, 25), (25, 25, 190), (25, 190, 25))):
        height, width, transform = grid_for(geometries[footprint])
        valid = np.ones((height, width), dtype=np.uint8)
        if footprint == "after":
            hole = {"type": "Polygon", "coordinates": [geometries["common_valid"]["coordinates"][1]]}
            valid -= rasterize([hole], out_shape=valid.shape, transform=transform, dtype="uint8")
        rgb = (np.array(color, dtype=np.uint8)[:, None, None] + np.arange(width, dtype=np.uint8)) * valid
        with rasterio.open(directory / f"{name}.tif", "w", driver="GTiff", height=height, width=width,
                           count=3, dtype="uint8", nodata=0, crs=crs, transform=transform) as target:
            target.write(rgb)
    if not rebuild:
        for file in RESULTS.values():
            shutil.copyfile(REFERENCE.with_name(file), directory / file)
        return

    height, width, transform = grid_for(geometries["before"])
    valid = rasterize([geometries["common_valid"]], out_shape=(height, width), transform=transform)
    changed = rasterize([geometries["change"]], out_shape=(height, width), transform=transform)
    for variant, data in (("changed", changed), ("zero", np.zeros_like(changed))):
        with rasterio.open(directory / RESULTS[variant], "w", driver="GTiff", height=height, width=width,
                           count=1, dtype="uint8", nodata=255, crs=crs, transform=transform) as target:
            target.write(np.where(valid, data, 255).astype(np.uint8), 1)


def verify_raster(path, variant, *, require_same_bytes=True):
    crs, geometries = load_reference()
    height, width, transform = grid_for(geometries["before"])
    with rasterio.open(path) as raster:
        expected_grid = ("GTiff", CRS.from_string(crs), height, width, transform, 1, ("uint8",), 255, [MaskFlags.nodata])
        found_grid = (raster.driver, raster.crs, raster.height, raster.width, raster.transform,
                      raster.count, raster.dtypes, raster.nodata, raster.mask_flag_enums[0])
        if found_grid != expected_grid or len(raster.files) != 1:
            raise ValueError(f"{path}: grid or NoData does not match the reference geometry")
        actual = raster.read(1)

    # Independent point-in-rectangle comparison using pixel centers, without rasterize.
    xs = transform.c + (np.arange(width) + 0.5) * transform.a
    ys = transform.f + (np.arange(height) + 0.5) * transform.e

    def inside(ring):
        left, bottom, right, top = rect_bounds(ring)
        return ((left < xs) & (xs < right))[None, :] & ((bottom < ys) & (ys < top))[:, None]

    exterior, hole = geometries["common_valid"]["coordinates"]
    change, = geometries["change"]["coordinates"]
    valid = inside(exterior) & ~inside(hole)
    changed = inside(change) if variant == "changed" else False
    expected = np.where(valid, changed, 255)
    if not np.array_equal(actual, expected):
        row, column = np.argwhere(actual != expected)[0]
        raise ValueError(f"{path}: pixel ({row}, {column}) does not match the reference geometry")
    digest = sha256(path.read_bytes()).hexdigest()
    if require_same_bytes and digest != sha256(REFERENCE.with_name(RESULTS[variant]).read_bytes()).hexdigest():
        raise ValueError(f"{path}: GeoTIFF SHA256 differs from the pinned ticket75-v1 file")
    return {
        "counts": {str(value): int(np.count_nonzero(actual == value)) for value in (0, 1, 255)},
        "sha256": digest,
    }


async def seed_saved_results(db, user_id, records, directory):
    """Use the disposable server's database session and normal result identity."""
    from models.system_models import SystemModel, SystemModelVersion
    from services.binary_change.artifacts import binary_storage_root, persist_binary_artifact
    from schemas.binary_change.contracts import CreateBinaryChangeTask
    from services.binary_change.submissions import submit_binary_task
    from services.personal_tasks.attempts import record_inference_outcome
    from tests.support.model_package_fixtures import change_manifest

    model = SystemModel(model_type="change-detection", model_name=MODEL_NAME)
    db.add(model)
    await db.flush()
    versions = []
    for revision in ("1.0.0", "2.0.0"):
        manifest = change_manifest(version=revision, alignment="first-grid-nearest/v1")
        digest = sha256(revision.encode()).hexdigest()
        version = SystemModelVersion(
            model_id=model.id, version=revision, status="AVAILABLE",
            framework="pytorch", input_description="隔离环境已保存成果", input_bands=manifest["input_bands"],
            resource_requirements=manifest["resources"], code_config_sha256=digest,
            weight_sha256=digest, package_sha256=digest, image_digest=f"fixture@sha256:{digest}",
            manifest=manifest, storage_key=digest[:32],
        )
        db.add(version)
        versions.append(version)
    await db.flush()
    model.production_version_id = versions[0].id
    await db.commit()

    images = {record["name"]: record["image_id"] for record in records}
    ids = {}
    for variant, after in zip(RESULTS, IMAGE_NAMES[1:]):
        path = directory / RESULTS[variant]
        counts = verify_raster(path, variant)["counts"]
        result, job = await submit_binary_task(
            db, user_id, CreateBinaryChangeTask(
                before_image_id=images[IMAGE_NAMES[0]], after_image_id=images[after], model_id=model.id,
            ),
        )
        with rasterio.open(path) as raster:
            report = {
                "shape": [raster.height, raster.width], "crs": raster.crs.to_string(),
                "transform": list(raster.transform)[:6], "valid_pixels": counts["0"] + counts["1"],
                "histogram": {"0": counts["0"], "1": counts["1"]},
            }
        result.artifact = persist_binary_artifact(path, binary_storage_root(), result.id, report=report)
        job.started_at = datetime.now(timezone.utc)
        job.record_success()
        result.succeeded_at = job.finished_at
        await record_inference_outcome(db, job)
        await db.commit()
        ids[variant] = result.id
    return {"model_id": model.id, "next_version_id": versions[1].id, "task_ids": ids}


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--directory", required=True, type=Path)
    parser.add_argument("--changed", type=Path, help="Verify this downloaded 8%% result instead")
    parser.add_argument("--zero", type=Path, help="Verify this downloaded zero-change result instead")
    parser.add_argument("command", choices=["prepare", "verify", "rebuild"])
    args = parser.parse_args()
    rebuild = args.command == "rebuild"
    if args.command in {"prepare", "rebuild"}:
        prepare(args.directory, rebuild=rebuild)
    _, geometries = load_reference()
    outputs = {"reference": reference_areas(geometries), "reference_sha256": sha256(REFERENCE.read_bytes()).hexdigest()}
    for variant, file in RESULTS.items():
        path = getattr(args, variant) or args.directory / file
        outputs[variant] = verify_raster(path, variant, require_same_bytes=not rebuild)
    print(json.dumps(outputs, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
