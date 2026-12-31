from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest
import rasterio
from PIL import Image
from rasterio.transform import from_origin

from crud.change import results as change_crud
from services.change import vector_export
from services.change.artifact_access import readable_artifact_path
from services.change.artifact_recovery import prepare_change_artifacts
from services.change.artifacts import InvalidChangeArtifacts, vector_source_artifact_metadata
from services.change.errors import ChangeResultError
from services.change.transition_matrix import compute_transition_matrix_m2
from services.change.vector_export import get_vector_source
from services.exports import artifacts as vector_artifacts
from utils.content_hash import FileIdentity


def _source(path: Path, pixels: list[int]) -> Path:
    with rasterio.open(
        path, "w", driver="GTiff", width=len(pixels), height=1, count=1,
        dtype="uint8", crs="EPSG:32651", transform=from_origin(500000, 3500000, 10, 10),
    ) as dataset:
        dataset.write(np.array([pixels], dtype=np.uint8), 1)
    return path


@pytest.fixture
def original_map(tmp_path, monkeypatch):
    source_paths = (
        _source(tmp_path / "before.tif", [4, 2, 2]),
        _source(tmp_path / "before-valid.tif", [1, 1, 1]),
        _source(tmp_path / "after.tif", [5, 2, 1]),
        _source(tmp_path / "after-valid.tif", [1, 1, 1]),
    )
    result = compute_transition_matrix_m2(*source_paths)
    root = tmp_path / "maps"
    monkeypatch.setenv("CHANGE_RESULT_ARTIFACT_DIR", str(root))
    source_version = {
        "analysis_identity_sha256": "original",
        "file_signatures": [asdict(FileIdentity.from_path(path)) for path in source_paths],
    }
    initial = prepare_change_artifacts(root, 41, result, source_paths=source_paths,
                                       source_version=source_version, batch_id="initial")
    try:
        metadata = initial.publish()
    finally:
        initial.cleanup()
    return root, result, source_paths, source_version, metadata


@pytest.mark.parametrize("damaged", ["transition.tif", "visualization.png", "legend.json"])
def test_repair_replaces_only_the_damaged_file(original_map, damaged):
    root, result, source_paths, source_version, metadata = original_map

    final = root / "41"
    damaged_path = final / damaged
    protected = {path: path.stat() for path in final.iterdir() if path != damaged_path}
    original_content = damaged_path.read_bytes()
    damaged_path.write_bytes(b"broken file")

    repair = prepare_change_artifacts(root, 41, result, source_paths=source_paths,
                                      source_version=source_version, metadata=metadata, batch_id="repair")
    assert damaged_path.read_bytes() == b"broken file"
    try:
        repaired = repair.publish()
    finally:
        repair.cleanup()

    assert damaged_path.read_bytes() == original_content
    for path, identity in protected.items():
        assert path.stat().st_ino == identity.st_ino
        assert path.stat().st_mtime_ns == identity.st_mtime_ns
    assert repaired["source_version"] == source_version
    assert repaired["transition_geotiff"]["sha256"] == metadata["transition_geotiff"]["sha256"]


def test_artifact_access_rejects_a_valid_png_with_replaced_pixels(original_map):
    root, result, _, _, metadata = original_map
    preview = root / "41" / "visualization.png"
    with Image.new("RGBA", (3, 1)) as incorrect:
        incorrect.save(preview)

    with pytest.raises(ChangeResultError) as error:
        readable_artifact_path(41, metadata, "visualization_png", None)

    assert error.value.data["missing_items"] == ["visualization.png"]
    assert readable_artifact_path(41, metadata, "transition_geotiff", result.grid, verify_all=True).name == "transition.tif"


def test_an_unchanged_checksum_does_not_override_the_saved_transition_counts(original_map):
    root, result, source_paths, source_version, metadata = original_map
    changed_counts = result.transition_pixel_counts.copy()
    changed_counts[29] = 0
    with pytest.raises(InvalidChangeArtifacts, match="转移像元数"):
        prepare_change_artifacts(root, 41, replace(result, transition_pixel_counts=changed_counts),
                                 source_paths=source_paths, source_version=source_version,
                                 metadata=metadata, batch_id="bad-counts")


def test_replaced_source_is_rejected_even_if_the_transition_counts_match(original_map):
    root, result, source_paths, source_version, metadata = original_map
    _source(source_paths[0], [2, 4, 2])
    _source(source_paths[2], [2, 5, 1])
    assert compute_transition_matrix_m2(*source_paths).transition_pixel_counts == result.transition_pixel_counts

    with pytest.raises(InvalidChangeArtifacts, match="识别文件已变更") as error:
        prepare_change_artifacts(root, 41, result, source_paths=source_paths,
                                 source_version=source_version, metadata=metadata, batch_id="changed-sources")

    assert error.value.missing_items == ["前期分类栅格", "后期分类栅格"]


def test_stopping_after_a_file_is_staged_keeps_the_original_and_clears_the_batch(original_map):
    root, result, source_paths, source_version, metadata = original_map
    preview = root / "41" / "visualization.png"
    preview.write_bytes(b"bad preview")

    class StopMapping(Exception):
        pass

    def checkpoint():
        if list(root.glob(".41.*.tmp/visualization.png")):
            raise StopMapping()

    with pytest.raises(StopMapping):
        prepare_change_artifacts(root, 41, result, source_paths=source_paths,
                                 source_version=source_version, metadata=metadata, batch_id="stop", checkpoint=checkpoint)

    assert preview.read_bytes() == b"bad preview"
    assert not list(root.glob(".41.*.tmp"))
    assert readable_artifact_path(41, metadata, "transition_geotiff", result.grid).is_file()


@pytest.mark.anyio
async def test_new_vector_is_blocked_for_damaged_raster_and_existing_source_key_is_preserved(original_map, monkeypatch):
    root, result, _, _, metadata = original_map
    row = SimpleNamespace(
        id=41, status="SUCCEEDED", mapping_status="SUCCEEDED", artifact_metadata=metadata,
        before_snapshot=None, after_snapshot=None, analysis_identity_sha256="original", calculated_at=None,
        crs=str(result.grid.crs), transform=list(result.grid.transform)[:6],
        raster_width=result.grid.width, raster_height=result.grid.height,
    )

    async def lookup(*_args):
        return row

    monkeypatch.setattr(change_crud, "get_history_by_id", lookup)
    original = await get_vector_source(None, 1, "41")
    assert original.generation_block is None

    (root / "41" / "transition.tif").write_bytes(b"truncated TIFF")
    damaged = await get_vector_source(None, 1, "41")

    assert damaged.generation_block.error_code == "CHANGE_MAPPING_RASTER_REQUIRED"
    assert damaged.fingerprint == original.fingerprint


@pytest.mark.anyio
@pytest.mark.parametrize("damaged,missing", [
    ("visualization.png", False), ("legend.json", False),
    ("visualization.png", True), ("legend.json", True), ("transition.tif", False),
])
async def test_old_vector_source_uses_the_raster_when_a_derivative_is_unavailable(original_map, monkeypatch, damaged, missing):
    root, result, _, _, metadata = original_map
    legacy_metadata = vector_source_artifact_metadata(metadata)
    del legacy_metadata["artifact_version"]
    row = SimpleNamespace(
        id=41, status="SUCCEEDED", mapping_status=None, artifact_metadata=legacy_metadata,
        before_snapshot=None, after_snapshot=None, analysis_identity_sha256="original", calculated_at=None,
        crs=str(result.grid.crs), transform=list(result.grid.transform)[:6],
        raster_width=result.grid.width, raster_height=result.grid.height,
    )

    async def lookup(*_args):
        return row

    async def verify(*_args):
        assert not missing, "缺少派生成品时不需要核实完整三件"
        raise ChangeResultError(409, "旧变化图文件校验失败", {
            "error_code": "CHANGE_MAPPING_UNVERIFIED", "missing_items": [damaged],
        })

    if missing:
        (root / "41" / damaged).unlink()
    monkeypatch.setattr(change_crud, "get_history_by_id", lookup)
    monkeypatch.setattr(vector_export, "verify_legacy_artifact_metadata", verify)
    source = await vector_artifacts.get_source(None, 1, "classification_change", "41")
    verify_source = vector_artifacts.generation_verifier(source)
    assert verify_source is not None
    if damaged == "transition.tif":
        with pytest.raises(vector_artifacts.ExportError) as error:
            await verify_source(None, 1, "41")
        assert error.value.error_code == "CHANGE_MAPPING_UNVERIFIED"
    else:
        await verify_source(None, 1, "41")
        stage = root / "vector"
        stage.mkdir()
        assert source.generate(stage, "gpkg").is_file()
