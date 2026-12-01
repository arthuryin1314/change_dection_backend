"""Build one independently deployable six-class land-cover package."""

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
from schemas.model_manifest import ModelManifest  # noqa: E402
from services.model_packages import parse_model_package  # noqa: E402


MODELS = {
    "da_dlv3": {
        "title": "DA-DLV3+", "weight": "best_epoch_weights.pth",
        "sha256": "82fb5f88152243874749f94b115b023fc6fd9950567458fa659087c5f3e1ad56",
        "files": ["adapter.py", "config.json", "environment.yml", "manifest.yml", "land_cover_adapter_contract.py",
                  "nets/__init__.py", "nets/deeplabv3_plus.py", "nets/dapsa_attention.py", "nets/mobilenetv2.py", "nets/xception.py"],
    },
    "unet": {
        "title": "U-Net", "weight": "best_epoch_weights.pth",
        "sha256": "99e5532d10117349d2a64f434549eb43ccb35db4bab57f31d0ebe49ff1919077",
        "files": ["adapter.py", "config.json", "environment.yml", "manifest.yml", "land_cover_adapter_contract.py",
                  "nets/__init__.py", "nets/unet.py", "nets/resnet.py", "nets/vgg.py"],
    },
    "unetformer": {
        "title": "UNetFormer", "weight": "unetformer.ckpt",
        "sha256": "2dd82589848f87685dbd3bb9b6b482927254f153f61f652759b2c3d3c43904c3",
        "files": ["adapter.py", "config.json", "environment.yml", "manifest.yml", "land_cover_adapter_contract.py",
                  "geoseg/__init__.py", "geoseg/models/__init__.py", "geoseg/models/UNetFormer.py"],
    },
    "transunet": {
        "title": "TransUNet", "weight": "best_model.pth",
        "sha256": "741a5e8c0961033b1037a37e95dd3a8b1fde057477cc5ad79968cec33d6a49a5",
        "files": ["adapter.py", "config.json", "environment.yml", "manifest.yml", "land_cover_adapter_contract.py",
                  "networks/__init__.py", "networks/vit_seg_configs.py", "networks/vit_seg_modeling.py", "networks/vit_seg_modeling_resnet_skip.py"],
    },
    "afenet": {
        "title": "AFENet", "weight": "best_epoch_weights.pth",
        "sha256": "e8bcb931bb32e65e1c4582fef938a4fc23a67fed5f4489dfe86c9695e21db266",
        "files": ["adapter.py", "config.json", "environment.yml", "manifest.yml", "land_cover_adapter_contract.py",
                  "model/__init__.py", "model/AFENet.py", "model/AFSIM.py", "model/Attention.py", "model/tensor_ops.py"],
    },
    "deepkanseg": {
        "title": "DeepKANSeg", "weight": "best_miou_weights.pth",
        "sha256": "2666bf46ef0037a143930b90e64bbf24ec5cdd0b6df20b9590c40f58ffc53589",
        "files": ["adapter.py", "config.json", "environment.yml", "manifest.yml", "land_cover_adapter_contract.py",
                  "deepkan_model/__init__.py", "deepkan_model/deepKAN_ResNet.py", "deepkan_model/kan.py"],
    },
    "wssnet_tiny": {
        "title": "WSSNet_Tiny", "weight": "wssnet_tiny_best.pth",
        "sha256": "058fb12556c29e66c5f8b2b7a7e2cad3d5da814b7f8fa90507208ad7e96a86ba",
        "files": ["adapter.py", "config.json", "environment.yml", "manifest.yml", "land_cover_adapter_contract.py"] +
                 [path.relative_to(ROOT / "model_packages" / "wssnet_tiny").as_posix()
                  for path in (ROOT / "model_packages" / "wssnet_tiny" / "models").rglob("*.py")],
    },
    "emcad": {
        "title": "EMCAD", "weight": "emcad_best.pth",
        "sha256": "770aadfad5e6511f9c556fa1af04b6a9f8feee712f6cedd5f5dab3bc2020c801",
        "files": ["adapter.py", "config.json", "environment.yml", "manifest.yml", "land_cover_adapter_contract.py", "emcad_compat_timm.py"] +
                 [path.relative_to(ROOT / "model_packages" / "emcad").as_posix()
                  for path in (ROOT / "model_packages" / "emcad").rglob("lib/*.py")],
    },
    "selfreg_unet": {
        "title": "SelfReg-UNet", "weight": "selfreg_unet_best.pth",
        "sha256": "faa201800f2212d734af9af69f94e4b784955953e6d06ada694e4f2175606c0b",
        "files": ["adapter.py", "config.json", "environment.yml", "manifest.yml", "land_cover_adapter_contract.py", "selfreg_compat_timm.py"] +
                 [path.relative_to(ROOT / "model_packages" / "selfreg_unet").as_posix()
                  for path in (ROOT / "model_packages" / "selfreg_unet").rglob("network/*.py")],
    },
    "efficientvim": {
        "title": "EfficientViM", "weight": "efficientvim_best.pth",
        "sha256": "085eedf21076a3109220af60ec7680821455b31fd186ec9a9bc518cf83a8a3c1",
        "files": ["adapter.py", "config.json", "environment.yml", "manifest.yml", "land_cover_adapter_contract.py",
                  "efficientvim_compat_timm.py", "efficientvim_compat_mm.py", "efficientViM.py", "efficientViM_utils.py", "configs/efficientvim.py"],
    },
}


def archive_filename(model: str, *, stem: str | None = None) -> str:
    source = ROOT / "model_packages" / model / "manifest.yml"
    manifest = ModelManifest.model_validate(yaml.safe_load(source.read_text(encoding="utf-8")))
    return f"{stem or model}-{manifest.version}.zip"


def build_package(model: str, weights: Path, output: Path) -> dict:
    spec = MODELS[model]
    with weights.open("rb") as source:
        digest = hashlib.file_digest(source, "sha256").hexdigest()
    if digest != spec["sha256"]:
        raise ValueError("生产权重 SHA256 不匹配；仅接受当前模型已核验的六类生产权重")
    assets = ROOT / "model_packages" / model
    output.parent.mkdir(parents=True, exist_ok=True)
    archive_path = None
    with NamedTemporaryFile(dir=output.parent, suffix=".zip", delete=False) as stream:
        archive_path = Path(stream.name)
    try:
        files = {name: assets / name for name in spec["files"]}
        files["weights/" + spec["weight"]] = weights
        with ZipFile(archive_path, "w", compression=ZIP_DEFLATED) as archive:
            for name, path in sorted(files.items()):
                info = ZipInfo(name, date_time=(2026, 11, 17, 0, 0, 0))
                info.compress_type = ZIP_DEFLATED
                info.create_system = 3
                info.external_attr = 0o100644 << 16
                if name.startswith("weights/"):
                    with path.open("rb") as source, archive.open(info, "w") as target:
                        copyfileobj(source, target)
                else:
                    archive.writestr(info, path.read_text(encoding="utf-8").replace("\r\n", "\n").encode("utf-8"))
        with archive_path.open("rb") as source, parse_model_package(source) as package:
            weight = next(asset for asset in package.assets if asset.kind == "weight")
            if weight.sha256 != spec["sha256"]:
                raise ValueError("打包期间生产权重发生变化")
            result = {"model_name": spec["title"], "version": package.manifest.version,
                      "weight_file_sha256": weight.sha256, "package_sha256": package.package_sha256,
                      "dependency_sha256": package.dependency_sha256}
        archive_path.replace(output)
        return result
    finally:
        if archive_path is not None:
            archive_path.unlink(missing_ok=True)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--model", choices=MODELS, required=True)
    parser.add_argument("--weights", type=Path, required=True)
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    ticket_dir = "ticket68" if args.model in {"wssnet_tiny", "emcad", "selfreg_unet", "efficientvim"} \
        else ("ticket66" if args.model in {"afenet", "deepkanseg"} else "ticket65")
    output = args.output or ROOT / ".tmp" / ticket_dir / archive_filename(args.model)
    print(json.dumps({"output": str(output.resolve()), **build_package(args.model, args.weights, output)}, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()
