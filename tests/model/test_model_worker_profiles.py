"""Approved environment and hardware constraints at the runtime boundary."""
from io import BytesIO
from pathlib import Path
import subprocess

import pytest

from model_worker.config import WorkerConfig
from model_worker.runtime import DockerRuntime, RuntimeFailure
from services.model.packages import parse_model_package
from tests.support.worker_fixtures import DEPENDENCY_HASH, GPU_IMAGE, gpu_config, gpu_package


ISSUE68_DEPENDENCY_HASHES = (
    "1b945353377e56f997f9edb8b9b1ca1fb1cb49b4d874980b7bfe9490e7e43f24",
)


@pytest.mark.parametrize("filename, timeout", [
    ("runtime-profiles.build.json", 90),
    ("runtime-profiles.inference.json", 3600),
])
def test_formal_worker_configs_preserve_timeouts_and_resource_limits(filename, timeout):
    config = WorkerConfig.read(Path("model_worker") / filename)

    assert config.timeout_seconds == timeout
    assert config.build_timeout_seconds == 600
    assert config.max_cpu_cores == 16
    assert config.max_memory_mb == 16384
    assert config.max_gpu_count == 1
    assert config.shm_mb == 64
    assert config.pids_limit == 128
    assert config.max_output_mb == 4096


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
