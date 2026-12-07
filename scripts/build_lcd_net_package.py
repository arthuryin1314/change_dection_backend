"""Build the LCD-Net package without importing or installing PyTorch."""
from argparse import ArgumentParser
import hashlib
import json
from pathlib import Path
from shutil import copyfileobj
import sys
from tempfile import NamedTemporaryFile
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo

import yaml

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from services.model_packages import parse_model_package  # noqa: E402

ASSETS = ROOT / "model_packages" / "lcd_net"
WEIGHT_SHA256 = "107cb9a00768bc70e3eafca89659150364f9570cfd35957b7bc34e87ecb4c6b6"
WEIGHT_PATH = "weights/LCD_Net_best_iou.pth"
FILES = ("adapter.py", "alignment.py", "environment.yml", "manifest.yml", "network/LCD_Net.py", "network/MobileNetV2.py")


def build_package(weights: Path, output: Path) -> dict:
    with weights.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != WEIGHT_SHA256:
            raise ValueError("生产权重 SHA256 不匹配；仅接受已核验的 LCD-Net binary92 权重")
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent, suffix=".zip", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        files = {name: ASSETS / name for name in FILES}
        files[WEIGHT_PATH] = weights
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
            for name, path in sorted(files.items()):
                info = ZipInfo(name, date_time=(2026, 10, 28, 0, 0, 0))
                info.compress_type = ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                if name == WEIGHT_PATH:
                    with path.open("rb") as source, archive.open(info, "w") as target:
                        copyfileobj(source, target)
                else:
                    # Git autocrlf must not change package/dependency identity.
                    archive.writestr(info, path.read_text(encoding="utf-8").encode("utf-8"))
        with temporary.open("rb") as source, parse_model_package(source) as package:
            weight = next(asset for asset in package.assets if asset.kind == "weight")
            if weight.sha256 != WEIGHT_SHA256:
                raise ValueError("打包期间生产权重 SHA256 发生变化")
            summary = {"model_name": "LCD-Net", "version": package.manifest.version,
                       "weight_file_sha256": weight.sha256, "package_sha256": package.package_sha256,
                       "dependency_sha256": package.dependency_sha256}
        temporary.replace(output)
        return summary
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--weights", type=Path, required=True, help="生产 output/binary92/LCD_Net_best_iou.pth")
    version = yaml.safe_load((ASSETS / "manifest.yml").read_text(encoding="utf-8"))["version"]
    parser.add_argument("--output", type=Path, default=ROOT / ".tmp" / "lcd-net" / f"lcd-net-{version}.zip")
    args = parser.parse_args()
    summary = build_package(args.weights, args.output)
    print(json.dumps({"output": str(args.output.resolve()), **summary}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
