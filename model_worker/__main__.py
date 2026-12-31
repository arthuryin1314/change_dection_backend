"""python -m model_worker --config /trusted/runtime-profiles.json [--once]"""
from argparse import ArgumentParser
import asyncio
from pathlib import Path
from uuid import uuid4

from dotenv import load_dotenv
from sqlalchemy.ext.asyncio import async_sessionmaker

from crud.inference.locks import release_advisory_lock, try_advisory_lock
from model_worker.config import WorkerConfig
from model_worker.heartbeat import worker_heartbeat
from model_worker.runtime import DockerRuntime
from model_worker.worker import BuildWorker
from model_worker.gpu_queue import GpuPool
from services.model.storage import get_model_asset_store


BUILD_WORKER_LOCK = 580058


async def serve(args):
    from config.db_config import async_engine

    # One serial build worker is sufficient for phase 1. A session lock dies
    # with its DB connection, permitting safe, explicit startup recovery.
    try:
        async with async_engine.connect() as connection:
            acquired = await try_advisory_lock(connection, BUILD_WORKER_LOCK)
            await connection.commit()
            if not acquired:
                raise RuntimeError("已有构建 Worker 持有锁")
            try:
                sessions = async_sessionmaker(async_engine, expire_on_commit=False)
                worker = BuildWorker(async_sessionmaker(connection, expire_on_commit=False),
                                     get_model_asset_store(),
                                     DockerRuntime(WorkerConfig.read(args.config), rebuild=args.rebuild), args.work_dir,
                                     gpu_pool=GpuPool(sessions))
                await worker.recover()
                if not args.recover_only:
                    async with worker_heartbeat(sessions, uuid4().hex, runtime=worker.runtime, kind="validation"):
                        while True:
                            processed = await worker.run_once()
                            if args.once:
                                break
                            if not processed:
                                await asyncio.sleep(2)
            finally:
                await release_advisory_lock(connection, BUILD_WORKER_LOCK)
                await connection.commit()
    finally:
        await async_engine.dispose()


def main():
    root = Path(__file__).resolve().parents[1]
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("--work-dir", type=Path, default=root / ".tmp" / "model-build-jobs")
    parser.add_argument("--once", action="store_true", help="处理最多一个待构建版本后退出")
    parser.add_argument("--rebuild", action="store_true", help="从受控离线目录重建环境，并核对原镜像摘要")
    parser.add_argument("--recover-only", action="store_true", help="只清理中断尝试并标记失败，不消费新任务")
    parser.add_argument("--env-file", type=Path, help="显式环境文件；手动验收使用隔离工具生成的 worker.env")
    args = parser.parse_args()
    if args.env_file is not None:
        if not args.env_file.is_file():
            raise RuntimeError("Worker环境文件不存在")
        load_dotenv(args.env_file, override=True, interpolate=False)
    else:
        load_dotenv(root / ".env")
    asyncio.run(serve(args))


if __name__ == "__main__":
    main()
