"""只读核对当前生产版本在构建和推理 Worker 中的运行环境配置。"""
from argparse import ArgumentParser
import asyncio
from pathlib import Path
import sys

from dotenv import dotenv_values
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

from model_worker.config import WorkerConfig
from models.system_models import SystemModel, SystemModelVersion
from schemas.model_manifest import ModelManifest


async def production_versions(database_url: str):
    model, version = SystemModel, SystemModelVersion
    query = (
        select(model.id.label("model_id"), model.model_name, model.production_version_id,
               version.version, version.status, version.manifest, version.dependency_sha256, version.image_digest)
        .outerjoin(version, (model.production_version_id == version.id) & (model.id == version.model_id))
        .where(model.production_version_id.is_not(None))
        .order_by(model.id)
    )
    engine = create_async_engine(database_url, hide_parameters=True)
    try:
        async with engine.connect() as connection:
            await connection.execute(text("SET TRANSACTION READ ONLY"))
            return (await connection.execute(query)).all()
    finally:
        await engine.dispose()


def check_versions(versions, configs: dict[str, WorkerConfig]) -> int:
    failed = 0
    for version in versions:
        label = f"{version.model_name} {version.version}（model_id={version.model_id}, version_id={version.production_version_id}）"
        if version.status != "AVAILABLE" or not version.dependency_sha256 or not version.image_digest:
            print(f"FAIL {label}，生产版本不可用或缺少依赖哈希／镜像摘要")
            failed += 1
            continue
        try:
            manifest = ModelManifest.model_validate(version.manifest)
        except ValidationError:
            print(f"FAIL {label}，模型清单不符合运行契约")
            failed += 1
            continue

        approved = []
        for worker, config in configs.items():
            matches = config.matching_profiles(manifest, version.dependency_sha256, version.image_digest)
            if len(matches) != 1:
                candidates = ", ".join(profile.id for profile in matches) or "无"
                print(f"FAIL {label} / {worker}，匹配到 {len(matches)} 条 profile（{candidates}）")
            elif matches[0].image_digest != version.image_digest:
                print(f"FAIL {label} / {worker}，profile {matches[0].id} 未固定生产版本的镜像摘要")
            else:
                approved.append(f"{worker}={matches[0].id}")

        if len(approved) == len(configs):
            print(f"OK   {label}，{', '.join(approved)}")
        else:
            print(f"     需要 {manifest.framework.name} {manifest.framework.version}, CUDA={manifest.cuda}, "
                  f"dependency_sha256={version.dependency_sha256}, image_digest={version.image_digest}")
            failed += 1

    print(f"生产版本 {len(versions)} 个，通过 {len(versions) - failed} 个，失败 {failed} 个")
    return int(failed > 0)


def main(argv=None) -> int:
    parser = ArgumentParser(description=__doc__)
    parser.add_argument("--env-file", type=Path, required=True, help="包含 DATABASE_URL 的环境文件")
    parser.add_argument("--build-config", type=Path, required=True, help="构建 Worker 实际使用的配置文件")
    parser.add_argument("--inference-config", type=Path, required=True, help="推理 Worker 实际使用的配置文件")
    args = parser.parse_args(argv)
    if not args.env_file.is_file():
        parser.error("环境文件不存在")
    database_url = dotenv_values(args.env_file, interpolate=False).get("DATABASE_URL")
    if not database_url:
        parser.error("环境文件缺少 DATABASE_URL")

    configs = {}
    for worker, path in (("构建", args.build_config), ("推理", args.inference_config)):
        try:
            configs[worker] = WorkerConfig.read(path)
        except (OSError, ValueError) as error:
            parser.error(f"无法加载{worker} Worker 配置 {path}：{error}")

    try:
        versions = asyncio.run(production_versions(database_url))
    except (OSError, ValueError, SQLAlchemyError) as error:
        print(f"无法只读查询生产版本（{type(error).__name__}），请检查数据库连接和目录表。", file=sys.stderr)
        return 2

    print(f"构建 Worker 配置 {args.build_config.resolve()}")
    print(f"推理 Worker 配置 {args.inference_config.resolve()}")
    return check_versions(versions, configs)


if __name__ == "__main__":
    raise SystemExit(main())
