"""Generate tiny upload-only fixtures for manual acceptance of ticket #56.

Run in the development environment. These packages contain synthetic weights
and cannot pass runtime validation or perform inference.
"""
from argparse import ArgumentParser
from io import BytesIO
from pathlib import Path
import sys
from zipfile import ZIP_DEFLATED, ZipFile


ROOT = Path(__file__).resolve().parents[1]


def main() -> None:
    sys.path.insert(0, str(ROOT))
    from tests.model_package_fixtures import package_bytes, valid_manifest

    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--output", type=Path, default=ROOT / ".tmp" / "ticket-56-packages")
    args = parser.parse_args()
    args.output.mkdir(parents=True, exist_ok=True)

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
        destination = args.output / name
        destination.write_bytes(content)
        print(destination.resolve())
    print("仅供上传验收：权重和适配器是合成样例，不能用于构建、验证或推理。")


if __name__ == "__main__":
    main()
