"""Check or import an offline snapshot of official administrative divisions."""

import argparse
import asyncio
from collections import Counter
from pathlib import Path

from dotenv import load_dotenv

from services.administrative_division.catalog import DEFAULT_SNAPSHOT, initialize_divisions, read_snapshot


async def import_snapshot(path: Path) -> int:
    load_dotenv()
    from config.db_config import AsyncSessionLocal, async_engine

    try:
        async with AsyncSessionLocal.begin() as session:
            return await initialize_divisions(session, path)
    finally:
        await async_engine.dispose()


def main() -> None:
    parser = argparse.ArgumentParser(description="核对或导入行政区划快照")
    parser.add_argument("--snapshot", type=Path, default=DEFAULT_SNAPSHOT, help="行政区划快照 JSON 文件")
    parser.add_argument("--check", action="store_true", help="只校验文件，不连接数据库")
    args = parser.parse_args()
    if args.check:
        snapshot = read_snapshot(args.snapshot)
        counts = Counter(division.level for division in snapshot.divisions)
        print(f"{snapshot.version} 省级 {counts[1]}、地级 {counts[2]}、县级 {counts[3]}")
    else:
        count = asyncio.run(import_snapshot(args.snapshot))
        print(f"数据库行政区划快照已就绪，共 {count} 条")


if __name__ == "__main__":
    main()
