"""Approved environment and hardware constraints at the runtime boundary."""
from io import BytesIO
from pathlib import Path
import subprocess

import pytest

from model_worker.config import WorkerConfig
from model_worker.runtime import DockerRuntime, RuntimeFailure
from services.model_packages import parse_model_package
from tests.worker_fixtures import DEPENDENCY_HASH, GPU_IMAGE, gpu_config, gpu_package


ISSUE68_DEPENDENCY_HASHES = (
    "9f02cc6fc933ed269d3d4cd3548b70305128178b298ddf82f84120895487a9fd",
    "7bc35746b4edb287f1b56b10ec615e58259ef65f24fec706f1ae6e93d97dd5ac",
    "729996b8c70b5eda162e4baac2828a5d78855aec7df0527e67b3abbe767e5b23",
    "2ca8061e84404b302302ff4356573249b12c41bc93579b1a700f2990730dd1de",
)


@pytest.mark.parametrize("dependency_sha256", ISSUE68_DEPENDENCY_HASHES)
def test_issue68_package_dependencies_are_approved(dependency_sha256):
    config = WorkerConfig.read(Path("model_worker/runtime-profiles.example.json"))
    matches = [
        profile for profile in config.profiles
        if profile.framework.name == "pytorch"
        and profile.framework.version == "2.7.1"
        and profile.cuda == "12.8"
        and dependency_sha256 in profile.dependency_sha256
    ]
    assert len(matches) == 1


@pytest.mark.parametrize("field,value", [("dependency", "0" * 64), ("framework", {"name": "pytorch", "version": "2.7.0"}), ("cuda", "12.6")])
def test_unapproved_environment_fails_before_container_engine(monkeypatch, field, value):
    def forbidden(*args, **kwargs):
        raise AssertionError("unapproved environment must not contact Docker")

    monkeypatch.setattr(subprocess, "run", forbidden)
    runtime = DockerRuntime(WorkerConfig.model_validate(gpu_config()))
    with parse_model_package(BytesIO(gpu_package())) as package:
        manifest = package.manifest.model_dump()
        dependency = package.dependency_sha256
        if field == "dependency":
            dependency = value
        else:
            manifest[field] = value
        with pytest.raises(RuntimeFailure) as failure:
            runtime.prepare(type(package.manifest).model_validate(manifest), dependency, None)
        assert failure.value.code == "ENVIRONMENT_NOT_APPROVED"


@pytest.mark.parametrize("capability,driver,free", [("5.2", "999.0", "99999"), ("12.0", "500.0", "99999"), ("12.0", "999.0", "1024")])
def test_validation_rejects_incompatible_hardware_without_loading_model(tmp_path, monkeypatch, capability, driver, free):
    def external(arguments, **kwargs):
        if arguments[0] == "nvidia-smi":
            return subprocess.CompletedProcess(arguments, 0, f"GPU-test-device, {capability}, {driver}, {free}\n", "")
        return subprocess.CompletedProcess(arguments, 0, '[{"Id":"' + GPU_IMAGE + '"}]', "")

    monkeypatch.setattr(subprocess, "run", external)
    runtime = DockerRuntime(WorkerConfig.model_validate(gpu_config()))
    with parse_model_package(BytesIO(gpu_package())) as package:
        digest, _ = runtime.prepare(package.manifest, DEPENDENCY_HASH, None)
        with pytest.raises(RuntimeFailure) as failure:
            runtime.validate(package.manifest, digest, tmp_path, "rs-test-device")
        assert failure.value.code == "GPU_UNAVAILABLE"
