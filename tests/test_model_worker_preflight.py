"""Production approval must agree with the selection each Worker actually makes."""
from types import SimpleNamespace

import pytest

from model_worker.config import WorkerConfig
from scripts.model_worker_preflight import check_versions
from tests.model_package_fixtures import valid_manifest
from tests.worker_fixtures import DEPENDENCY_HASH, GPU_IMAGE, gpu_config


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
