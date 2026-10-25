"""Docker runtime boundary; only the standalone worker uses this module."""
from contextlib import ExitStack
import csv
import hashlib
import json
from pathlib import Path
import platform
import re
import shutil
import subprocess
import time

import numpy as np
import rasterio
from rasterio.transform import from_origin

from model_worker.config import WorkerConfig


class RuntimeFailure(Exception):
    def __init__(self, code: str, message: str, logs: str = ""):
        super().__init__(message)
        self.code = code
        self.logs = logs


ROOT = Path(__file__).resolve().parents[1]


def _command(arguments, *, timeout=30, check=True):
    try:
        result = subprocess.run(arguments, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise RuntimeFailure("ENGINE_TIMEOUT", "容器引擎命令超时") from error
    if check and result.returncode:
        raise RuntimeFailure("ENGINE_ERROR", "容器引擎命令失败", (result.stdout + result.stderr)[-32768:])
    return result


class DockerRuntime:
    def __init__(self, config: WorkerConfig, *, rebuild=False):
        self.config = config
        self.rebuild = rebuild
        self.prepared_profiles = {}

    def prepare(self, manifest, dependency_sha256, pinned_digest):
        profiles = [profile for profile in self.config.profiles if (
            profile.framework == manifest.framework and profile.cuda == manifest.cuda
            and dependency_sha256 in profile.dependency_sha256
            and (pinned_digest is None or profile.image_digest is None or profile.image_digest == pinned_digest))]
        if len(profiles) != 1:
            raise RuntimeFailure("ENVIRONMENT_NOT_APPROVED", "依赖哈希、框架、CUDA 或已绑定镜像未匹配唯一受控运行环境")
        profile = profiles[0]
        logs = f"Approved offline environment: {profile.id}\n"
        reference = pinned_digest if pinned_digest is not None else profile.image_digest
        image = None if reference is None else _command(["docker", "image", "inspect", reference], check=False)
        if image is None or image.returncode or self.rebuild:
            if profile.build_context is None:
                raise RuntimeFailure("IMAGE_MISSING", "受控镜像尚未准备，且未配置离线构建目录", image.stderr)
            # Only operator-owned, preapproved Dockerfiles are accepted. Model
            # package Dockerfiles/environment commands never enter this build.
            dockerfile = (profile.build_context / "Dockerfile").read_text(encoding="utf-8")
            bases = re.findall(r"^FROM\s+(\S+)", dockerfile, re.MULTILINE | re.IGNORECASE)
            if not bases or any(not re.fullmatch(r"[^\s]+@sha256:[a-f0-9]{64}", base) for base in bases):
                raise RuntimeFailure("BUILD_POLICY", "离线构建的所有基础镜像必须固定摘要")
            for base in bases:
                _command(["docker", "image", "inspect", base])
            tag = "rs-approved-build:" + hashlib.sha256((profile.id + dependency_sha256).encode()).hexdigest()[:24]
            built = _command(["docker", "build", "--network", "none", "--pull=false", "--tag", tag, str(profile.build_context)],
                             timeout=self.config.build_timeout_seconds)
            logs += (built.stdout + built.stderr)[-32768:]
            image = _command(["docker", "image", "inspect", tag])
        actual = json.loads(image.stdout)[0]["Id"]
        if reference is not None and actual != reference:
            raise RuntimeFailure("IMAGE_CHANGED", "构建结果与受控环境镜像摘要不一致", logs)
        self.prepared_profiles[actual] = profile
        return actual, logs + "Runtime image verified by immutable ID; model assets excluded."

    def cleanup(self, name):
        existing = _command(["docker", "container", "inspect", name], check=False)
        if existing.returncode:
            if "No such" in existing.stderr:
                return
            raise RuntimeFailure("CLEANUP_FAILED", "无法确认验证容器是否存在", existing.stderr)
        _command(["docker", "rm", "--force", name])

    def validate(self, manifest, image_digest, workspace, name):
        config = self.config
        resources = manifest.resources
        if (resources.cpu_cores > config.max_cpu_cores or resources.memory_mb > config.max_memory_mb
                or resources.gpu_count > config.max_gpu_count):
            raise RuntimeFailure("RESOURCE_POLICY", "模型资源声明超过 Worker 的部署上限")
        profile = self.prepared_profiles[image_digest]
        input_dir, output_dir, runtime = workspace / "input", workspace / "output", workspace / "runtime"
        for directory in (input_dir, output_dir, runtime):
            directory.mkdir()
            directory.chmod(0o777 if directory == output_dir else 0o755)
        for relative in ("rs_runner/__init__.py", "schemas/model_manifest.py", "utils/classification_contract.py", "model_worker/container_entry.py"):
            target = runtime / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, target)
        inputs = self._inputs(manifest, input_dir)
        devices = self._gpu_devices(profile, resources.gpu_count)
        options = ["docker", "create", "--name", name, "--label", "rs.model-validation=true",
                   "--user", "65534:65534", "--network", "none", "--read-only", "--cap-drop", "ALL",
                   "--security-opt", "no-new-privileges", "--cpus", str(resources.cpu_cores),
                   "--memory", f"{resources.memory_mb}m", "--memory-swap", f"{resources.memory_mb}m",
                   "--shm-size", f"{config.shm_mb}m", "--pids-limit", str(config.pids_limit),
                   "--ulimit", "fsize=16777216:16777216", "--ulimit", "nofile=256:256",
                   "--tmpfs", "/tmp:rw,noexec,nosuid,size=64m,mode=1777",
                   "--log-driver", "local", "--log-opt", "max-size=1m", "--log-opt", "max-file=2",
                   "--env", "PYTHONDONTWRITEBYTECODE=1", "--env", "PYTHONUNBUFFERED=1", "--env", "HOME=/tmp",
                   "--env", "CUDA_CACHE_PATH=/tmp/cuda-cache", "--workdir", "/model"]
        for source, target, readonly in ((workspace / "model", "/model", True), (input_dir, "/input", True),
                                          (runtime, "/runtime", True), (output_dir, "/output", False)):
            options += ["--mount", f"type=bind,source={source.resolve()},target={target}" + (",readonly" if readonly else "")]
        if devices:
            options += ["--gpus", '"device=' + ",".join(devices) + '"', "--env", "NVIDIA_VISIBLE_DEVICES=" + ",".join(devices)]
        else:
            options += ["--env", "NVIDIA_VISIBLE_DEVICES=void"]
        options += ["--entrypoint", "python", image_digest, "-u", "/runtime/model_worker/container_entry.py"]
        _command(options)
        deadline = time.monotonic() + config.timeout_seconds
        try:
            _command(["docker", "start", name])
            while True:
                state = json.loads(_command(["docker", "inspect", name]).stdout)[0]["State"]
                if not state["Running"]:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeFailure("TIMEOUT", "验证容器超过运行时限")
                time.sleep(0.2)
            logs = self._logs(name)
            if state["OOMKilled"]:
                raise RuntimeFailure("OOM", "验证容器超过内存限制", logs)
            if state["ExitCode"] != 0:
                raise RuntimeFailure("NONZERO_EXIT", f'验证容器非零退出：{state["ExitCode"]}', logs)
            report = self._check_output(manifest, inputs, output_dir / "mask.tif")
            report["gpu_count"] = len(devices)
            return report, logs
        except RuntimeFailure as error:
            error.logs = (error.logs + "\n" + self._logs(name))[-32768:]
            raise
        finally:
            # The caller retains Worker/GPU ownership until cleanup returns.
            self.cleanup(name)

    @staticmethod
    def _logs(name):
        result = _command(["docker", "logs", "--tail", "150", name], check=False)
        return (result.stdout + result.stderr)[-32768:]

    @staticmethod
    def _inputs(manifest, directory):
        paths = []
        for index in range(manifest.inputs):
            path = directory / f"{index}.tif"
            count = max(manifest.input_bands)
            data = np.full((count, 7, 9), index + 1, dtype=manifest.input_dtype)
            with rasterio.open(path, "w", driver="GTiff", width=9, height=7, count=count,
                               dtype=manifest.input_dtype, crs="EPSG:4528", nodata=0,
                               transform=from_origin(500000, 3200000, 0.8, 0.8)) as dataset:
                data[:, 1, 2] = 0
                if index:
                    data[:, 5, 7] = 0
                dataset.write(data)
            paths.append(path)
        return paths

    @staticmethod
    def _check_output(manifest, inputs, path):
        if not path.is_file() or path.is_symlink():
            raise RuntimeFailure("OUTPUT_MISSING", "验证未产生掩膜 GeoTIFF")
        if path.stat().st_size > 16 * 1024 * 1024:
            raise RuntimeFailure("OUTPUT_INVALID", "验证输出大小超限")
        try:
            with ExitStack() as stack:
                sources = [stack.enter_context(rasterio.open(item)) for item in inputs]
                output = stack.enter_context(rasterio.open(path))
                first = sources[0]
                if (output.driver, output.width, output.height, output.crs, output.transform, output.count, output.dtypes, output.nodata) != (
                        "GTiff", first.width, first.height, first.crs, first.transform, 1, ("uint8",), 255):
                    raise ValueError("输出类型、CRS、transform、尺寸或 nodata 不符合契约")
                valid = np.logical_and.reduce([(source.read_masks(manifest.input_bands) > 0).all(axis=0) for source in sources])
                data = output.read(1)
                if not np.array_equal(data != 255, valid) or np.any(data[valid] >= len(manifest.classes)):
                    raise ValueError("输出类别范围或有效掩膜不符合契约")
                classes, counts = np.unique(data, return_counts=True)
                return {"inputs": len(inputs), "valid_pixels": int(valid.sum()), "histogram": dict(zip(map(str, classes), map(int, counts))),
                        "shape": [output.height, output.width], "crs": str(output.crs), "transform": list(output.transform)[:6]}
        except Exception as error:
            raise RuntimeFailure("OUTPUT_INVALID", str(error)) from error

    @staticmethod
    def _gpu_devices(profile, count):
        if count == 0:
            return []
        result = _command(["nvidia-smi", "--query-gpu=uuid,compute_cap,driver_version,memory.free", "--format=csv,noheader,nounits"])
        minimum = tuple(map(int, profile.minimum_driver[platform.system()].split(".")))
        eligible = []
        for uuid, capability, driver, free in csv.reader(result.stdout.splitlines(), skipinitialspace=True):
            architecture = "sm_" + capability.strip().replace(".", "")
            if (architecture in profile.architectures and tuple(map(int, driver.strip().split("."))) >= minimum
                    and int(free.strip()) >= profile.minimum_free_mb):
                eligible.append((int(free.strip()), uuid.strip()))
        if len(eligible) < count:
            raise RuntimeFailure("GPU_UNAVAILABLE", "没有满足架构、驱动及空闲显存约束的 GPU")
        # The standalone worker holds a PostgreSQL singleton lock. That lock
        # also serializes GPU use across worker processes in this deployment.
        return [uuid for _, uuid in sorted(eligible, reverse=True)[:count]]
