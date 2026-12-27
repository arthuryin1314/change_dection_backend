"""python -m inference_worker --env-file worker.env --config approved.json"""
from argparse import ArgumentParser
import asyncio
import json
import logging
from pathlib import Path

from dotenv import load_dotenv


logger = logging.getLogger(__name__)


async def serve(args):
    from asyncpg import CannotConnectNowError, PostgresConnectionError, TooManyConnectionsError
    from sqlalchemy.exc import DBAPIError, TimeoutError as PoolTimeoutError
    from config.db_config import AsyncSessionLocal, async_engine
    # Register ClassificationResult's FK targets before the first ORM flush.
    # Standalone workers do not import the Web application's model registry.
    from models import users as user_metadata  # noqa: F401
    from models import images as image_metadata  # noqa: F401
    from models import ml_models as legacy_model_metadata  # noqa: F401
    from inference_worker.heartbeat import worker_heartbeat
    from inference_worker.worker import InferenceWorker
    from model_worker.config import WorkerConfig
    from model_worker.runtime import DockerRuntime
    from services.identification.storage import classification_result_root
    from services.model.storage import get_model_asset_store

    worker = InferenceWorker(AsyncSessionLocal, get_model_asset_store(),
                             DockerRuntime(WorkerConfig.read(args.config)), args.work_dir,
                             classification_result_root())
    try:
        async with worker_heartbeat(AsyncSessionLocal, worker.worker_id):
            if args.recover_only:
                await worker.recover()
                return
            while True:
                try:
                    processed = await worker.run_once()
                except (ConnectionError, TimeoutError, PoolTimeoutError, PostgresConnectionError,
                        CannotConnectNowError, TooManyConnectionsError, DBAPIError) as error:
                    if args.once or (isinstance(error, DBAPIError) and not error.connection_invalidated):
                        raise
                    logger.warning("推理服务暂时无法连接数据库，等待恢复 worker=%s", worker.worker_id)
                    processed = False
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
