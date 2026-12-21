"""Production approval must agree with the selection each Worker actually makes."""
import json
from types import SimpleNamespace
from xml.etree import ElementTree

import pytest

from model_worker.config import WorkerConfig
from scripts import model_worker_preflight
from scripts.model_worker_preflight import check_versions
from tests.support.model_package_fixtures import valid_manifest
from tests.support.worker_fixtures import DEPENDENCY_HASH, GPU_IMAGE, gpu_config


@pytest.fixture
def production_version():
    profile = gpu_config()["profiles"][0]
    return SimpleNamespace(
        model_id=1, model_name="Production", production_version_id=2, version="1.0.0",
        status="AVAILABLE", dependency_sha256=DEPENDENCY_HASH, image_digest=GPU_IMAGE,
        manifest=valid_manifest(framework=profile["framework"], cuda=profile["cuda"]),
    )


def test_valid_production_version_requires_both_worker_configs(production_version, capsys):
    build = WorkerConfig.model_validate(gpu_config())
    inference = WorkerConfig.model_validate(gpu_config())
    inference.profiles[0].id = "inference-approved"

    assert check_versions([production_version], {"构建": build, "推理": inference}) == 0
    assert "构建=torch271-cu128, 推理=inference-approved" in capsys.readouterr().out


@pytest.mark.parametrize("worker, overrides", [
    ("构建", {"dependency_sha256": ["0" * 64]}),
    ("构建", {"image_digest": "sha256:" + "0" * 64}),
    ("推理", {"framework": {"name": "pytorch", "version": "2.7.0"}}),
    ("推理", {"cuda": "12.6"}),
])
def test_reports_exact_identity_mismatch_for_either_worker(production_version, capsys, worker, overrides):
    configs = {name: gpu_config() for name in ("构建", "推理")}
    configs[worker]["profiles"][0].update(overrides)
    configs = {name: WorkerConfig.model_validate(config) for name, config in configs.items()}

    assert check_versions([production_version], configs) == 1
    assert f"/ {worker}，匹配到 0 条 profile" in capsys.readouterr().out


@pytest.mark.parametrize("keep_pinned, expected", [
    (False, "profile dynamic 未固定生产版本的镜像摘要"),
    (True, "匹配到 2 条 profile（torch271-cu128, dynamic）"),
])
def test_dynamic_build_profile_does_not_approve_production(production_version, capsys, keep_pinned, expected):
    config = gpu_config()
    dynamic = dict(config["profiles"][0], id="dynamic", image_digest=None, build_context="offline-build")
    config["profiles"] = config["profiles"] + [dynamic] if keep_pinned else [dynamic]
    build = WorkerConfig.model_validate(gpu_config())
    inference = WorkerConfig.model_validate(config)

    assert check_versions([production_version], {"构建": build, "推理": inference}) == 1
    assert expected in capsys.readouterr().out


def write_run_config(directory, module, working_directory, parameters):
    component = ElementTree.Element("component")
    configuration = ElementTree.SubElement(component, "configuration")
    for name, value in {
        "WORKING_DIRECTORY": working_directory.as_posix(),
        "SCRIPT_NAME": module,
        "MODULE_MODE": "true",
        "PARAMETERS": parameters,
    }.items():
        ElementTree.SubElement(configuration, "option", name=name, value=value)
    filename = {"model_worker": "model_build_worker.xml", "inference_worker": "model_inference_worker.xml"}
    ElementTree.ElementTree(component).write(directory / filename[module], encoding="utf-8")


def test_cli_loads_each_workers_run_configuration(tmp_path, monkeypatch, production_version, capsys):
    run_configs = tmp_path / "runConfigurations"
    run_configs.mkdir()
    working_directory = tmp_path / "worker files"
    working_directory.mkdir()
    database_url = "postgresql+asyncpg://host/acceptance"
    (working_directory / "worker env").write_text(f"DATABASE_URL={database_url}\n", encoding="utf-8")
    build_path = working_directory / "build profiles.json"
    build_path.write_text(json.dumps(gpu_config()), encoding="utf-8")
    inference_path = working_directory / "inference profiles.json"
    inference = gpu_config()
    inference["profiles"][0]["id"] = "inference-approved"
    inference["timeout_seconds"] = 3600
    inference_path.write_text(json.dumps(inference), encoding="utf-8")
    write_run_config(run_configs, "model_worker", working_directory,
                     '--env-file "worker env" --config "build profiles.json" --work-dir build-jobs')
    write_run_config(run_configs, "inference_worker", working_directory,
                     f'--env-file="worker env" --config "{inference_path.as_posix()}"')

    async def read_only_database(url):
        assert url == database_url
        return [production_version]

    monkeypatch.setattr(model_worker_preflight, "production_versions", read_only_database)

    assert model_worker_preflight.main(["--run-config-dir", str(run_configs)]) == 0
    output = capsys.readouterr().out
    assert "构建=torch271-cu128, 推理=inference-approved" in output
    assert f"推理 Worker 配置 {inference_path}，超时 3600 秒" in output


@pytest.mark.parametrize("has_production_version", [False, True])
def test_cli_rejects_missing_required_production_models(
    tmp_path, monkeypatch, production_version, capsys, has_production_version,
):
    env_file = tmp_path / "worker.env"
    env_file.write_text("DATABASE_URL=postgresql+asyncpg://host/acceptance\n", encoding="utf-8")
    config = tmp_path / "profiles.json"
    config.write_text(json.dumps(gpu_config()), encoding="utf-8")

    async def read_only_database(_):
        return [production_version] if has_production_version else []

    monkeypatch.setattr(model_worker_preflight, "production_versions", read_only_database)

    assert model_worker_preflight.main([
        "--env-file", str(env_file), "--build-config", str(config), "--inference-config", str(config),
        "--require-model", "Production", "--require-model", "LCD-Net",
    ]) == 1
    error = capsys.readouterr().err
    assert "缺少指定模型的生产版本" in error
    assert "LCD-Net" in error
    assert ("Production" in error) is not has_production_version
