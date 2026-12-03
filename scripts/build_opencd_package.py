"""Build independent HANet and Changer ZIPs without importing Torch."""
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

MODELS = {
    "hanet": ("HANet", "best_mIoU_epoch_91.pth", "7c3427b662c1f74f53488fb7afc6a120f80552bc6d21ed89aa176485dfc1b10e"),
    "changer": ("Changer", "best_mIoU_epoch_88.pth", "14e27c9b5edd3be8c3e9478b735427e671378afbb6288244e583be8139290401"),
}


def build_package(model: str, weights: Path, output: Path) -> dict:
    title, checkpoint, expected = MODELS[model]
    with weights.open("rb") as source:
        if hashlib.file_digest(source, "sha256").hexdigest() != expected:
            raise ValueError("生产权重 SHA256 不匹配；仅接受当前模型已核验的检查点")
    assets = ROOT / "model_packages" / model
    files = {name: assets / name for name in ("adapter.py", "config.json", "environment.yml", "manifest.yml")}
    # Bundle the validated LCD-Net implementation so each ZIP can align on its own.
    files["alignment.py"] = assets.parent / "lcd_net" / "alignment.py"
    files.update({path.relative_to(assets).as_posix(): path for path in (assets / "opencd").rglob("*.py")})
    weight_path = "weights/" + checkpoint
    files[weight_path] = weights
    output.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=output.parent, suffix=".zip", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        with ZipFile(temporary, "w", compression=ZIP_DEFLATED) as archive:
            for name, path in sorted(files.items()):
                info = ZipInfo(name, date_time=(2026, 10, 28, 0, 0, 0))
                info.compress_type = ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                if name == weight_path:
                    with path.open("rb") as source, archive.open(info, "w") as target:
                        copyfileobj(source, target)
                else:
                    archive.writestr(info, path.read_text(encoding="utf-8").encode("utf-8"))
        with temporary.open("rb") as source, parse_model_package(source) as package:
            weight = next(asset for asset in package.assets if asset.kind == "weight")
            if weight.sha256 != expected:
                raise ValueError("打包期间生产权重 SHA256 发生变化")
            result = {"model_name": title, "version": package.manifest.version,
                      "weight_file_sha256": expected, "package_sha256": package.package_sha256,
                      "dependency_sha256": package.dependency_sha256}
        temporary.replace(output)
        return result
    finally:
        temporary.unlink(missing_ok=True)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=MODELS, required=True)
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    output = args.output
    if output is None:
        manifest_path = ROOT / "model_packages" / args.model / "manifest.yml"
        version = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))["version"]
        output = ROOT / ".tmp" / "opencd" / f"{args.model}-{version}.zip"
    print(json.dumps({"output": str(output.resolve()), **build_package(args.model, args.weights, output)},
                     ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
