"""Compare a trusted EfficientViM ZIP with its original MMSeg checkpoint on one RGB tile.

Run in a CUDA PyTorch environment with the training package's legacy import
dependencies (including timm, OpenCV, yapf and prettytable) available.
"""

from argparse import ArgumentParser
import hashlib
from importlib import import_module
import json
import os
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from zipfile import ZipFile

import numpy as np
import torch
import yaml


CHECKPOINT = Path("EfficientViM-main/weights/VOC2025/best_mIoU_iter_4503.pth")
PROBABILITY_ATOL = 1e-5


def sha256(stream):
    digest = hashlib.sha256()
    for block in iter(lambda: stream.read(1024 * 1024), b""):
        digest.update(block)
    return digest.hexdigest()


def reference_probabilities(training_root, checkpoint, tile_path):
    sys.path[:0] = [str(training_root / "seg_pkgs"), str(training_root / "EfficientViM-main/segmentation")]
    try:
        import mmcv
        from mmseg.apis.inference import LoadImage
        from mmseg.datasets.pipelines import Compose
        from mmseg.models import build_segmentor

        import_module("efficientViM")  # Registers the original backbone in MMSeg.
        payload = torch.load(checkpoint, map_location="cpu", weights_only=False)
        config = mmcv.Config.fromstring(payload["meta"]["config"], ".py")
        config.model.backbone.init_cfg = None  # Full trained state supplies every parameter.
        model = build_segmentor(config.model)
        model.load_state_dict(payload["state_dict"], strict=True)
        model.eval().cuda()

        image = mmcv.imread(str(tile_path))
        if image.shape != (512, 512, 3) or not np.any(image != image[0, 0, :]):
            raise ValueError("Use a spatially nonuniform 512×512 RGB tile.")
        pipeline = Compose([LoadImage(), *config.data.test.pipeline[1:]])
        batch = pipeline({"img": image})
        with torch.inference_mode():
            probabilities = model.inference(
                batch["img"][0].unsqueeze(0).cuda(), [batch["img_metas"][0].data], rescale=True
            )
        return image[:, :, ::-1].copy(), probabilities.cpu().numpy(), payload["meta"]["exp_name"]
    finally:
        del sys.path[:2]
        sys.modules.pop("efficientViM", None)
        sys.modules.pop("efficientViM_utils", None)


def package_probabilities(package, checkpoint, rgb):
    with TemporaryDirectory(prefix="efficientvim-parity-") as directory:
        root = Path(directory)
        with ZipFile(package) as archive:
            manifest = yaml.safe_load(archive.read("manifest.yml"))
            with archive.open(manifest["weights"][0]) as packaged_weights, checkpoint.open("rb") as original_weights:
                packaged_hash = sha256(packaged_weights)
                if packaged_hash != sha256(original_weights):
                    raise ValueError("Original checkpoint and package weight SHA256 differ.")
            archive.extractall(root)

        tile = rgb.transpose(2, 0, 1)[None].astype(np.float32)
        tile *= manifest["normalization"]["scale"]
        tile += manifest["normalization"]["offset"]
        current_dir = Path.cwd()
        os.chdir(root)
        sys.path.insert(0, directory)
        try:
            module, name = manifest["entrypoint"].split(":")
            adapter = getattr(import_module(module), name)()
            adapter.load()
            return adapter.predict(tile), manifest["version"], packaged_hash
        finally:
            sys.path.pop(0)
            os.chdir(current_dir)


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--training-root", type=Path, required=True, help="Original four-model training directory")
    parser.add_argument("--package", type=Path, required=True, help="Trusted model ZIP")
    parser.add_argument("--tile", type=Path, required=True, help="Nonuniform 512×512 RGB image")
    args = parser.parse_args()

    torch.set_num_threads(2)
    torch.backends.cuda.matmul.allow_tf32 = False
    torch.backends.cudnn.allow_tf32 = False
    training_root = args.training_root.resolve()
    checkpoint = training_root / CHECKPOINT
    rgb, expected, config = reference_probabilities(training_root, checkpoint, args.tile.resolve())
    actual, version, weight_sha256 = package_probabilities(args.package.resolve(), checkpoint, rgb)
    delta = np.abs(actual - expected)
    expected_mask = expected.argmax(axis=1)
    actual_mask = actual.argmax(axis=1)
    changed_pixels = int(np.count_nonzero(expected_mask != actual_mask))
    max_difference = float(delta.max())
    print(json.dumps({
        "version": version,
        "checkpoint_config": config,
        "weight_sha256": weight_sha256,
        "tile": args.tile.name,
        "tile_pixels": int(expected_mask.size),
        "mask_mismatch_pixels": changed_pixels,
        "probability_max_abs_error": max_difference,
        "probability_mean_abs_error": float(delta.mean()),
        "probability_atol": PROBABILITY_ATOL,
    }, indent=2))
    return 0 if changed_pixels == 0 and max_difference <= PROBABILITY_ATOL else 1


if __name__ == "__main__":
    raise SystemExit(main())
