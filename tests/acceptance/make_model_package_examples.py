"""Generate model ZIP examples for upload or packaging tutorials.

Run in the development environment. These packages contain synthetic weights
and cannot pass runtime validation or perform inference.
"""
from argparse import ArgumentParser
from io import BytesIO
from pathlib import Path
import sys
from tempfile import TemporaryDirectory
from zipfile import ZIP_DEFLATED, ZipFile, ZipInfo


ROOT = Path(__file__).resolve().parents[2]


TUTORIAL_ADAPTER = """\
import json
from pathlib import Path

{alignment_import}from model import load_for_inference


class ModelAdapter:
{alignment_method}    def load(self):
        config = json.loads(Path("config.json").read_text(encoding="utf-8"))
        self.model = load_for_inference(config["checkpoint"])

    def predict(self, {batches}):
        return self.model.predict({batches})
"""


def write_tutorial_package(output: Path, manifest: dict) -> None:
    import yaml

    from services.model.packages import parse_model_package

    is_change = manifest["inputs"] == 2
    dependencies = ["python=3.11", "pytorch=2.5", "numpy"]
    if is_change:
        dependencies.append("rasterio")
    files = {
        "manifest.yml": yaml.safe_dump(manifest, allow_unicode=True, sort_keys=False),
        "environment.yml": yaml.safe_dump({
            "name": f"{manifest['model_type']}-example",
            "dependencies": dependencies,
        }, sort_keys=False),
        "adapter.py": TUTORIAL_ADAPTER.format(
            alignment_import="from alignment import align_pair\n" if is_change else "",
            alignment_method="    align_pair = staticmethod(align_pair)\n\n" if is_change else "",
            batches="batch_before, batch_after" if is_change else "batch",
        ),
        "model.py": 'def load_for_inference(checkpoint):\n    raise NotImplementedError("Replace with your model and real weights")\n',
        "weights/model.pth": "Synthetic weight for package structure checks only.\n",
        "config.json": '{"checkpoint": "weights/model.pth"}\n',
    }
    if is_change:
        files["alignment.py"] = (ROOT / "tests" / "fixtures" / "pair_alignment.py").read_text(encoding="utf-8")
    stream = BytesIO()
    with TemporaryDirectory() as temporary:
        staging = Path(temporary)
        for name, content in files.items():
            target = staging / name
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_text(content, encoding="utf-8", newline="\n")
        with ZipFile(stream, "w") as archive:
            for name in files:
                archive.writestr(ZipInfo(name), (staging / name).read_bytes(), compress_type=ZIP_DEFLATED)
    with parse_model_package(stream):
        output.write_bytes(stream.getbuffer())
    print(output.resolve())


def main() -> None:
    sys.path.insert(0, str(ROOT))
    from tests.support.model_package_fixtures import change_manifest, package_bytes, valid_manifest

    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--tutorial", action="store_true", help="生成打包教程结构样例")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    default_dir = "ticket-79-packages" if args.tutorial else "ticket-56-packages"
    output = args.output if args.output is not None else ROOT / ".tmp" / default_dir
    output.mkdir(parents=True, exist_ok=True)
    if args.tutorial:
        write_tutorial_package(output / "land-cover-structure-example.zip", valid_manifest())
        write_tutorial_package(output / "change-detection-structure-example.zip",
                               change_manifest(alignment="first-grid-nearest/v1"))
        print("仅供包结构检查：请替换示例模型源码和合成权重，才能验证真实推理。")
        return

    v1 = package_bytes()
    packages = {
        "land-cover-v1.zip": v1,
        "land-cover-v2.zip": package_bytes(
            valid_manifest(version="2.0.0", batch_size=2),
            extra={"weights/model.pth": b"fixture-weight-v2"},
        ),
        "same-version-changed-weight.zip": package_bytes(
            extra={"weights/model.pth": b"different-weight-with-same-version"},
        ),
        "bad-path.zip": package_bytes(extra={"../outside.py": b"# must never be extracted"}),
        "bad-resource.zip": package_bytes(valid_manifest(
            resources={"cpu_cores": 0, "memory_mb": 4096, "gpu_count": 0},
        )),
    }
    stream = BytesIO()
    with ZipFile(BytesIO(v1)) as source, ZipFile(stream, "w", ZIP_DEFLATED) as target:
        for entry in source.infolist():
            if entry.filename != "manifest.yml":
                target.writestr(entry.filename, source.read(entry))
    packages["missing-manifest.zip"] = stream.getvalue()

    for name, content in packages.items():
        destination = output / name
        destination.write_bytes(content)
        print(destination.resolve())
    print("仅供上传验收：权重和适配器是合成样例，不能用于构建、验证或推理。")


if __name__ == "__main__":
    main()
