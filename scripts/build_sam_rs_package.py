"""Build the SAM_RS land-cover package without importing model code first."""

from argparse import ArgumentParser
import hashlib
import json
from pathlib import Path
from shutil import copyfileobj
import sys
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services.model_packages import parse_model_package  # noqa: E402


WEIGHT_SHA256 = "2860d0fb9a288590df023ec76f51578ba7a83f030ea0296b870a3872f284b68c"
WEIGHT_FILE = "weights/sam_rs_last.pth"
ASSETS = ROOT / "model_packages" / "sam_rs"
FILES = (
    "adapter.py",
    "config.json",
    "environment.yml",
    "land_cover_adapter_contract.py",
    "manifest.yml",
    "model/__init__.py",
    "model/UNetFormer.py",
)


def build_package(weights: Path, output: Path) -> dict:
    with weights.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    if digest != WEIGHT_SHA256:
        raise ValueError("生产权重 SHA256 不匹配；仅接受已核验的 SAM_RS VOC2025 checkpoint")

    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent, suffix=".zip", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        files = {name: ASSETS / name for name in FILES}
        files[WEIGHT_FILE] = weights
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
            for name, path in sorted(files.items()):
                info = ZipInfo(name, date_time=(2026, 11, 19, 0, 0, 0))
                info.compress_type = ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                if name == WEIGHT_FILE:
                    with path.open("rb") as source, archive.open(info, "w") as target:
                        copyfileobj(source, target)
                else:
                    archive.writestr(info, path.read_text(encoding="utf-8").replace("\r\n", "\n").encode("utf-8"))

        with temporary.open("rb") as source, parse_model_package(source) as package:
            weight = next(asset for asset in package.assets if asset.kind == "weight")
            if weight.sha256 != WEIGHT_SHA256:
                raise ValueError("打包期间生产权重发生变化")
            result = {
                "model_name": "SAM_RS",
                "version": package.manifest.version,
                "weight_file_sha256": weight.sha256,
                "package_sha256": package.package_sha256,
                "dependency_sha256": package.dependency_sha256,
            }
        temporary.replace(output)
        return result
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--output", type=Path, default=ROOT / ".tmp" / "ticket67" / "sam-rs-1.0.0.zip")
    args = parser.parse_args()
    print(json.dumps({"output": str(args.output.resolve()), **build_package(args.weights, args.output)},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
