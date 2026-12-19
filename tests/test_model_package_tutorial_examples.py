from hashlib import sha256
from pathlib import Path
import subprocess
import sys
from zipfile import ZipFile

import pytest

from services.model_packages import parse_model_package


@pytest.fixture
def tutorial_packages(tmp_path):
    result = subprocess.run(
        [sys.executable, "-X", "utf8", "-m", "tests.acceptance.make_model_package_examples",
         "--tutorial", "--output", str(tmp_path)],
        cwd=Path(__file__).resolve().parents[1],
        capture_output=True,
        text=True,
        encoding="utf-8",
    )
    assert result.returncode == 0, result.stderr
    return tmp_path


def test_land_cover_tutorial_package_passes_platform_structure_check(tutorial_packages):
    path = tutorial_packages / "land-cover-structure-example.zip"
    with ZipFile(path) as archive:
        assert {"manifest.yml", "environment.yml", "adapter.py", "model.py", "config.json"} <= set(archive.namelist())
        weight = archive.read("weights/model.pth")
    with path.open("rb") as source, parse_model_package(source) as package:
        assert package.manifest.inputs == 1
        assert package.manifest.output.contract == "land-cover-6/v1"
        assert package.manifest.alignment is None
        assert package.manifest.entrypoint == "adapter:ModelAdapter"
        assert [(asset.path, asset.sha256) for asset in package.assets if asset.kind == "weight"] == [
            ("weights/model.pth", sha256(weight).hexdigest()),
        ]


def test_change_tutorial_package_passes_platform_structure_check_with_alignment(tutorial_packages):
    path = tutorial_packages / "change-detection-structure-example.zip"
    with ZipFile(path) as archive:
        assert {"manifest.yml", "environment.yml", "adapter.py", "model.py", "config.json",
                "alignment.py"} <= set(archive.namelist())
        weight = archive.read("weights/model.pth")
    with path.open("rb") as source, parse_model_package(source) as package:
        assert package.manifest.inputs == 2
        assert package.manifest.alignment == "first-grid-nearest/v1"
        assert package.manifest.output.contract == "change-detection-2/v1"
        assert package.manifest.output.nodata == 255
        assert [(asset.path, asset.sha256) for asset in package.assets if asset.kind == "weight"] == [
            ("weights/model.pth", sha256(weight).hexdigest()),
        ]
