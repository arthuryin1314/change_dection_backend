"""Trusted entrypoint mounted read-only in each validation container."""
import importlib
import json
from pathlib import Path
import sys
import traceback

sys.path.insert(0, "/runtime")

import yaml  # noqa: E402
from rs_runner import AdapterContractError, AdapterExecutionError, PAIRED_INPUT_FAILURES, RunnerInputError, run  # noqa: E402
from rs_runner.alignment import AlignmentValidationError  # noqa: E402
from schemas.model_manifest import ModelManifest  # noqa: E402


def main():
    manifest = ModelManifest.model_validate(yaml.safe_load(Path("/model/manifest.yml").read_text()))
    sys.path.insert(0, "/model")
    module, name = manifest.entrypoint.split(":")
    try:
        adapter = getattr(importlib.import_module(module), name)()
    except Exception as error:
        raise AdapterExecutionError("适配器入口导入或构造失败") from error
    result = run(manifest, [Path(f"/input/{index}.tif") for index in range(manifest.inputs)],
                 Path("/output/mask.tif"), adapter)
    print(json.dumps({"valid_pixels": result.valid_pixels, "batches": result.batches}), flush=True)


if __name__ == "__main__":
    try:
        main()
    except tuple(PAIRED_INPUT_FAILURES) as error:
        status, code, _ = PAIRED_INPUT_FAILURES[type(error)]
        diagnostic = {"code": code, "message": str(error)}
        if isinstance(error, AlignmentValidationError):
            traceback.print_exc()
            diagnostic.update(source=error.source, checks=error.checks)
        print(json.dumps(diagnostic, ensure_ascii=False), file=sys.stderr, flush=True)
        raise SystemExit(status)
    except (AdapterContractError, AdapterExecutionError, RunnerInputError) as error:
        print(json.dumps({"code": type(error).__name__, "message": str(error)}, ensure_ascii=False), file=sys.stderr)
        traceback.print_exc()
        raise SystemExit(2)
