"""Repeatable CPU-only ticket #57 acceptance using synthetic GeoTIFFs."""

from argparse import ArgumentParser
from dataclasses import asdict
import json
from pathlib import Path
import sys

import numpy as np
import rasterio
from rasterio.transform import from_origin
import yaml


ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from rs_runner import (  # noqa: E402
    AdapterContractError, AdapterExecutionError, RunnerInputError, change_probabilities, run,
)
from schemas.model.manifest import ModelManifest  # noqa: E402
from tests.support.model_package_fixtures import change_manifest, valid_manifest  # noqa: E402


class DemoAdapter:
    """A deterministic fake, with no framework, weights, GPU or network."""

    def __init__(self, case):
        self.case = case
        self.calls = 0

    def load(self):
        if self.case == "load-failure":
            raise RuntimeError("demo: 权重加载失败")

    def predict(self, first, *additional):
        self.calls += 1
        if self.case == "late-failure" and self.calls > 3:
            raise RuntimeError("demo: 已写入首条带后的推理失败")
        n, _, h, w = first.shape
        if self.case == "bad-probabilities":
            return np.full((n, 6, h, w), np.nan, dtype=np.float32)
        if self.case == "sigmoid":
            return change_probabilities(np.full((n, 1, h, w), 0.75, dtype=np.float32), change_channel=0)
        if self.case in ("softmax", "mismatch"):
            probabilities = np.empty((n, 2, h, w), dtype=np.float32)
            probabilities[:, 0], probabilities[:, 1] = 0.8, 0.2
            return change_probabilities(probabilities, change_channel=0)
        probabilities = np.zeros((n, 6, h, w), dtype=np.float32)
        indices = first[:, 0].astype(np.intp) % 6
        np.put_along_axis(probabilities, indices[:, None], 1, axis=1)
        return probabilities


def prepare(directory):
    directory.mkdir(parents=True, exist_ok=True)
    data = np.tile(np.arange(9, dtype=np.uint8) % 6, (3, 7, 1))
    data[:, 1, 2] = 255
    profile = dict(driver="GTiff", width=9, height=7, count=3, dtype="uint8",
                   nodata=255, crs="EPSG:4528", transform=from_origin(500000, 3200000, 0.8, 0.8))
    for name in ("first", "second", "misaligned"):
        values = data.copy()
        if name != "first":
            values[:, 5, 7] = 255
        settings = dict(profile)
        if name == "misaligned":
            settings["transform"] = from_origin(500001, 3200000, 0.8, 0.8)
        with rasterio.open(directory / f"{name}.tif", "w", **settings) as dataset:
            dataset.write(values)
    options = dict(tile_size=4, overlap=2, size_divisor=2, batch_size=2,
                   normalization={"scale": 1.0, "offset": 0.0})
    manifests = {
        "land-cover": valid_manifest(class_mapping=[5, 4, 3, 2, 1, 0], **options),
        "change": change_manifest(threshold=0.7, **options),
    }
    for name, manifest in manifests.items():
        (directory / f"{name}.yml").write_text(yaml.safe_dump(manifest, allow_unicode=True), encoding="utf-8")
    print(f"已准备合成样例：{directory.resolve()}")


def inspect(path):
    with rasterio.open(path) as dataset:
        values = dataset.read(1)
        classes, counts = np.unique(values, return_counts=True)
        print(json.dumps({"path": str(path.resolve()), "shape": list(dataset.shape),
                          "crs": str(dataset.crs), "transform": list(dataset.transform)[:6],
                          "nodata": dataset.nodata, "histogram": dict(zip(map(str, classes), map(int, counts))),
                          "valid_pixels": int(np.count_nonzero(dataset.read_masks(1)))}, ensure_ascii=False))


def main():
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--directory", type=Path, default=ROOT / ".tmp" / "ticket-57")
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare")
    infer = commands.add_parser("run")
    infer.add_argument("case", choices=["land-cover", "sigmoid", "softmax", "mismatch", "bad-probabilities", "load-failure", "late-failure"])
    infer.add_argument("--output", type=Path)
    view = commands.add_parser("inspect")
    view.add_argument("path", type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.directory)
        return 0
    if args.command == "inspect":
        inspect(args.path)
        return 0
    paired = args.case in ("sigmoid", "softmax", "mismatch")
    manifest_path = args.directory / ("change.yml" if paired else "land-cover.yml")
    manifest = ModelManifest.model_validate(yaml.safe_load(manifest_path.read_text(encoding="utf-8")))
    inputs = [args.directory / "first.tif"]
    if paired:
        inputs.append(args.directory / ("misaligned.tif" if args.case == "mismatch" else "second.tif"))
    output = args.output if args.output is not None else args.directory / f"{args.case}.tif"
    try:
        result = run(manifest, inputs, output, DemoAdapter(args.case))
    except (RunnerInputError, AdapterContractError, AdapterExecutionError) as error:
        print(f"{type(error).__name__}: {error}", file=sys.stderr)
        if error.__cause__ is not None:
            print(f"原因：{error.__cause__}", file=sys.stderr)
        return 2
    print(json.dumps(asdict(result), default=str, ensure_ascii=False))
    inspect(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
