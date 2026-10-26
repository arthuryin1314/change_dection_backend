"""python -m inference_worker --env-file worker.env --config approved.json"""
from argparse import ArgumentParser
import asyncio
import json
import os
from pathlib import Path

from dotenv import load_dotenv


async def serve(args):
    from config.db_config import AsyncSessionLocal, async_engine
    # Register ClassificationResult's FK targets before the first ORM flush.
    # Standalone workers do not import the Web application's model registry.
    from models import users as user_metadata  # noqa: F401
    from models import images as image_metadata  # noqa: F401
    from models import ml_models as legacy_model_metadata  # noqa: F401
    from inference_worker.worker import InferenceWorker
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime
    from utils.model_asset_storage import LocalModelAssetStore

    worker = InferenceWorker(AsyncSessionLocal, LocalModelAssetStore(Path(os.environ.get("MODEL_ASSET_DIR", "uploads/private-model-assets"))),
                             DockerRuntime(WorkerConfig.read(args.config)), args.work_dir,
                             Path(os.environ.get("CLASSIFICATION_RESULT_DIR", "uploads/classification_results")))
    try:
        await worker.recover()
        while not args.recover_only:
            processed = await worker.run_once()
            if args.once:
                print(json.dumps({"processed": processed}), flush=True)
                break
            if not processed:
                await asyncio.sleep(2)
    finally:
        await async_engine.dispose()


def main():
    root = Path(__file__).resolve().parents[1]
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--config", required=True, type=Path)
    parser.add_argument("--env-file", type=Path)
    parser.add_argument("--work-dir", type=Path, default=root / ".tmp" / "inference-jobs")
    parser.add_argument("--once", action="store_true")
    parser.add_argument("--recover-only", action="store_true")
    args = parser.parse_args()
    if args.env_file is not None:
        if not args.env_file.is_file():
            raise RuntimeError("Worker 环境文件不存在")
        load_dotenv(args.env_file, override=True, interpolate=False)
    else:
        load_dotenv(root / ".env")
    asyncio.run(serve(args))


if __name__ == "__main__":
    main()
