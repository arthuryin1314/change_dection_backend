import json
from pathlib import Path
import subprocess
import sys

import pytest
import rasterio


def run_sample(directory, command):
    return subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "tests.acceptance.ticket75_acceptance",
         "--directory", str(directory), command],
        cwd=Path(__file__).resolve().parents[2], capture_output=True, text=True, encoding="utf-8",
    )


@pytest.mark.parametrize(("row", "column"), [(4, 8), (6, 3), (0, 0)], ids=["hole", "changed", "outside"])
def test_sample_cli_checks_geometry_and_detects_wrong_labels(tmp_path, row, column):
    prepared = run_sample(tmp_path, "prepare")
    assert prepared.returncode == 0, prepared.stderr
    results = json.loads(prepared.stdout)
    assert results["changed"]["counts"] == {"0": 92, "1": 8, "255": 68}
    assert results["zero"]["counts"] == {"0": 100, "1": 0, "255": 68}
    assert results["reference"] == {"valid_area_m2": 1_000_000, "changed_area_m2": 80_000, "change_ratio": 0.08}

    with rasterio.open(tmp_path / "binary-changed.tif", "r+") as raster:
        pixels = raster.read(1)
        pixels[row, column] = 0
        raster.write(pixels, 1)
    invalid = run_sample(tmp_path, "verify")
    assert invalid.returncode != 0
    assert "does not match the reference geometry" in invalid.stderr
