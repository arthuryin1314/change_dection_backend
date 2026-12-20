"""Verify the exact release ZIP with the approved Worker image and real runner."""

from argparse import ArgumentParser, ArgumentTypeError
import hashlib
import json
from pathlib import Path
import re
import shutil
import sys
from tempfile import NamedTemporaryFile, TemporaryDirectory
from uuid import uuid4

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from model_worker.config import WorkerConfig  # noqa: E402
from model_worker.runtime import DockerRuntime, RuntimeFailure  # noqa: E402
from services.model.packages import parse_model_package  # noqa: E402


def geotiff_companions(path):
    return (path.with_name(path.name + ".msk"), path.with_name(path.name + ".aux.xml"))


def sha256_argument(value: str) -> str:
    if not re.fullmatch(r"[0-9a-fA-F]{64}", value):
        raise ArgumentTypeError("SHA256 必须是 64 位十六进制字符串")
    return value.lower()


def require_hash(name, expected, actual):
    if expected != actual:
        raise ValueError(f"{name} 不匹配（预期 {expected}，实际 {actual}）")


def save_verified_result(source, target):
    target.parent.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=target.parent, prefix=f".{target.name}.", delete=False) as stream:
        temporary = Path(stream.name)
    try:
        shutil.copyfile(source, temporary)
        temporary.replace(target)
    finally:
        temporary.unlink(missing_ok=True)


def verify_release(args):
    archive = args.archive.resolve(strict=True)
    result_path = args.result.absolute() if args.result is not None else None
    if result_path is not None:
        if any(path.exists() or path.is_symlink() for path in geotiff_companions(result_path)):
            raise ValueError("结果路径已有 GeoTIFF 掩膜或辅助文件，请指定新的结果文件名")
        protected_paths = [archive]
        for path in args.inputs or ():
            protected_paths.extend((path, *geotiff_companions(path)))
        for path in protected_paths:
            if result_path.resolve() == path.resolve() or (
                    result_path.exists() and path.exists() and result_path.samefile(path)):
                raise ValueError("结果 GeoTIFF 不能覆盖归档 ZIP 或原始影像")
    with archive.open("rb") as source:
        zip_hash = hashlib.file_digest(source, "sha256").hexdigest()
        require_hash("ZIP SHA256", args.zip_sha256, zip_hash)
        package = parse_model_package(source)

    name = f"rs-release-{uuid4().hex}"
    with package, TemporaryDirectory(prefix=f"{name}-") as directory:
        require_hash("package_sha256", args.package_sha256, package.package_sha256)
        require_hash("dependency_sha256", args.dependency_sha256, package.dependency_sha256)
        weights = {asset.path: asset.sha256 for asset in package.assets if asset.kind == "weight"}
        require_hash("权重 SHA256", sorted(args.weight_sha256), sorted(weights.values()))

        manifest = package.manifest
        workspace = Path(directory)
        model = workspace / "model"
        for asset in package.assets:
            asset_target = model / asset.path
            asset_target.parent.mkdir(parents=True, exist_ok=True)
            with asset.source.open("rb") as source, asset_target.open("xb") as destination:
                shutil.copyfileobj(source, destination)
            asset_target.chmod(0o644)

        runtime = DockerRuntime(WorkerConfig.read(args.profiles))
        image, _ = runtime.prepare(manifest, package.dependency_sha256, None)
        try:
            # The Worker runs load and predict, validates every probability batch,
            # and checks the resulting GeoTIFF against its input fixture.
            output, _ = runtime.validate(manifest, image, workspace, name, source_paths=args.inputs)
        finally:
            # Also cover interruption or Docker errors during container creation.
            runtime.cleanup(name)

        if not output["valid_pixels"]:
            raise ValueError("验收影像必须包含有效预测")
        if args.inputs is None and not output["histogram"].get(str(manifest.output.nodata), 0):
            raise ValueError("验收影像必须同时覆盖有效预测和 nodata")
        report = {
            "archive": str(archive),
            "zip_sha256": zip_hash,
            "package_sha256": package.package_sha256,
            "dependency_sha256": package.dependency_sha256,
            "weights": weights,
            "model_type": manifest.model_type,
            "version": manifest.version,
            "output_contract": manifest.output.contract,
            "nodata": manifest.output.nodata,
            "overlap": manifest.overlap,
            "image_digest": image,
            "output": output,
        }
        if result_path is not None:
            save_verified_result(workspace / "output" / "mask.tif", result_path)
            report["result"] = str(result_path)
        return report


def main() -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path, help="The archived release ZIP")
    parser.add_argument("--profiles", type=Path, required=True, help="Approved Worker profile configuration")
    parser.add_argument("--zip-sha256", type=sha256_argument, required=True)
    parser.add_argument("--package-sha256", type=sha256_argument, required=True)
    parser.add_argument("--dependency-sha256", type=sha256_argument, required=True)
    parser.add_argument("--weight-sha256", type=sha256_argument, action="append", required=True,
                        help="SHA256 of each raw weight file; repeat for packages with multiple weights")
    parser.add_argument("--inputs", type=Path, nargs=2, metavar=("BEFORE", "AFTER"),
                        help="Ordered original GeoTIFFs for a dual-input release")
    parser.add_argument("--result", type=Path, help="Save the verified mask GeoTIFF")
    args = parser.parse_args()
    try:
        result = verify_release(args)
    except RuntimeFailure as error:
        print(f"{error.code} {error}\n{error.logs}".rstrip(), file=sys.stderr)
        return 1
    except (OSError, ValueError) as error:
        print(error, file=sys.stderr)
        return 1
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
