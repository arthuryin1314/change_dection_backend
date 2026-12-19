"""只读核对当前生产版本在构建和推理 Worker 中的运行环境配置。"""
from argparse import ArgumentError, ArgumentParser
import asyncio
from pathlib import Path
import shlex
import sys
from xml.etree import ElementTree

from dotenv import dotenv_values
from pydantic import ValidationError
from sqlalchemy import select, text
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.ext.asyncio import create_async_engine

ROOT = Path(__file__).resolve().parents[1]
if not __package__:
    sys.path.insert(0, str(ROOT))

from model_worker.config import WorkerConfig  # noqa: E402
from models.system_models import SystemModel, SystemModelVersion  # noqa: E402
from schemas.model_manifest import ModelManifest  # noqa: E402


def worker_run_paths(path: Path, module: str) -> tuple[Path, Path]:
    options = {
        option.attrib["name"]: option.attrib["value"]
        for option in ElementTree.parse(path).findall("./configuration/option")
    }
    if options["MODULE_MODE"] != "true" or options["SCRIPT_NAME"] != module:
        raise ValueError(f"应以模块模式启动 {module}")
    working_directory = ROOT / options["WORKING_DIRECTORY"].replace("$PROJECT_DIR$", ROOT.as_posix())

    parser = ArgumentParser(add_help=False, allow_abbrev=False, exit_on_error=False)
    parser.add_argument("--env-file")
    parser.add_argument("--config")
    # Normalize Windows path separators before shell-style quote splitting.
    parameters = shlex.split(options["PARAMETERS"].replace("\\", "/"))
    args, _ = parser.parse_known_args(parameters)
    if not args.env_file or not args.config:
        raise ValueError("必须显式指定 --env-file 和 --config")
    env_file = working_directory / args.env_file.replace("$PROJECT_DIR$", ROOT.as_posix())
    config_path = working_directory / args.config.replace("$PROJECT_DIR$", ROOT.as_posix())
    return env_file.resolve(), config_path.resolve()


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
    parser.add_argument("--run-config-dir", type=Path, help="包含两份实际 Worker 启动配置的 PyCharm 目录")
    parser.add_argument("--env-file", type=Path, help="包含 DATABASE_URL 的环境文件")
    parser.add_argument("--build-config", type=Path, help="构建 Worker 实际使用的配置文件")
    parser.add_argument("--inference-config", type=Path, help="推理 Worker 实际使用的配置文件")
    parser.add_argument("--require-model", action="append", default=[], help="指定必需的生产模型名称，可重复")
    args = parser.parse_args(argv)
    if args.run_config_dir is not None:
        if any((args.env_file, args.build_config, args.inference_config)):
            parser.error("--run-config-dir 不能和显式环境文件或 Worker 配置混用")
        build_run = args.run_config_dir / "model_build_worker.xml"
        inference_run = args.run_config_dir / "model_inference_worker.xml"
        run_paths = []
        for path, module in ((build_run, "model_worker"), (inference_run, "inference_worker")):
            try:
                run_paths.append(worker_run_paths(path, module))
            except (OSError, ValueError, KeyError, ArgumentError, ElementTree.ParseError) as error:
                parser.error(f"无法读取 Worker 启动配置 {path}：{error}")
        (env_file, build_config), (inference_env, inference_config) = run_paths
        if env_file != inference_env:
            parser.error("两份 Worker 启动配置必须指向同一业务环境文件")
    else:
        if not all((args.env_file, args.build_config, args.inference_config)):
            parser.error("请指定 --run-config-dir，或同时指定 --env-file、--build-config 和 --inference-config")
        env_file, build_config, inference_config = args.env_file, args.build_config, args.inference_config

    if not env_file.is_file():
        parser.error("环境文件不存在")
    database_url = dotenv_values(env_file, interpolate=False).get("DATABASE_URL")
    if not database_url:
        parser.error("环境文件缺少 DATABASE_URL")

    configs = {}
    for worker, path in (("构建", build_config), ("推理", inference_config)):
        try:
            configs[worker] = WorkerConfig.read(path)
        except (OSError, ValueError) as error:
            parser.error(f"无法加载{worker} Worker 配置 {path}：{error}")

    try:
        versions = asyncio.run(production_versions(database_url))
    except (OSError, ValueError, SQLAlchemyError) as error:
        print(f"无法只读查询生产版本（{type(error).__name__}），请检查数据库连接和目录表。", file=sys.stderr)
        return 2

    print(f"构建 Worker 配置 {build_config.resolve()}")
    print(f"推理 Worker 配置 {inference_config.resolve()}，超时 {configs['推理'].timeout_seconds:g} 秒")
    status = check_versions(versions, configs)
    missing = sorted(set(args.require_model).difference(version.model_name for version in versions))
    if missing:
        print(f"FAIL 缺少指定模型的生产版本：{', '.join(missing)}", file=sys.stderr)
        return 1
    return status


if __name__ == "__main__":
    raise SystemExit(main())
