"""Docker runtime boundary; only the standalone worker uses this module."""
import asyncio
from collections.abc import Callable
from contextlib import ExitStack
import csv
import hashlib
import json
from pathlib import Path
import platform
import re
import shutil
import stat
import subprocess
import time

import numpy as np
import rasterio
from rasterio.transform import from_origin

from model_worker.config import RuntimeProfile, WorkerConfig
from models.inference_worker_status import WorkerGpuProfile
from rs_runner import INFERENCE_STARTED_MARKER, PAIRED_INPUT_FAILURES, input_count_error_message
from rs_runner.alignment import (
    ALIGNMENT_CHECKS, ALIGNMENT_VALIDATION_FAILED, after_validity_on_first_grid, band_validity,
)
from schemas.model.manifest import ModelManifest, package_path
from utils.gis.classification_storage import RasterGrid, crs_matches_grid


class RuntimeFailure(Exception):
    def __init__(self, code: str, message: str, logs: str = ""):
        super().__init__(message)
        self.code = code
        self.logs = logs
        self.alignment_diagnostic = None


async def run_blocking(function, *args, **kwargs):
    task = asyncio.create_task(asyncio.to_thread(function, *args, **kwargs))
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        # Keep DB/GPU ownership until the thread returns and cleanup can be confirmed.
        try:
            await task
        except Exception:
            pass
        raise


def materialize_assets(store, version, workspace):
    model = workspace / "model"
    model.mkdir(parents=True)
    for asset in version.asset_index:
        destination = model / package_path(asset["path"])
        destination.parent.mkdir(parents=True, exist_ok=True)
        try:
            asset_source = store.open_asset(version.storage_key, asset["sha256"])
        except FileNotFoundError as error:
            raise RuntimeFailure("ASSET_MISSING", f'保存的模型文件缺失（{asset["path"]}）。', str(error)) from error
        with asset_source as source, destination.open("xb") as target:
            digest = hashlib.sha256()
            size = 0
            while chunk := source.read(1024 * 1024):
                target.write(chunk)
                digest.update(chunk)
                size += len(chunk)
        if digest.hexdigest() != asset["sha256"] or size != asset["size"]:
            raise RuntimeFailure("ASSET_CHANGED", "平台保存的模型文件大小或校验值与上传时不符，无法继续验证。请联系开发人员。")


ROOT = Path(__file__).resolve().parents[1]
PAIRED_INPUT_EXIT_ERRORS = {status: (code, detail) for status, code, detail in PAIRED_INPUT_FAILURES.values()}


def _alignment_diagnostic(logs):
    # A model package can also write container logs. Keep only fixed vocabulary
    # and bounded structure, even if the runner's own line is unavailable.
    for line in reversed(logs.splitlines()):
        if not line.startswith("{") or len(line) > 512:
            continue
        try:
            entry = json.loads(line)
        except json.JSONDecodeError:
            continue
        if entry.get("code") != ALIGNMENT_VALIDATION_FAILED:
            continue
        source, checks = entry.get("source"), entry.get("checks")
        if (source in ("before", "after", "pair") and isinstance(checks, list)
                and 0 < len(checks) <= len(ALIGNMENT_CHECKS)
                and all(isinstance(check, str) and check in ALIGNMENT_CHECKS for check in checks)
                and len(set(checks)) == len(checks)):
            return {"source": source, "checks": checks}
        # An older runner may emit only the public failure code. Disregard
        # anything the adapter printed before the final failure record.
        break
    return None


def _command(arguments, *, timeout=30, check=True):
    try:
        result = subprocess.run(arguments, capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=timeout)
    except subprocess.TimeoutExpired as error:
        raise RuntimeFailure("ENGINE_TIMEOUT", "平台的容器服务响应超时，本次操作未完成。请联系开发人员。") from error
    except OSError as error:
        raise RuntimeFailure("ENGINE_ERROR", "暂时无法连接容器服务") from error
    if check and result.returncode:
        raise RuntimeFailure("ENGINE_ERROR", "平台的容器服务执行命令失败，无法继续验证。请联系开发人员。", (result.stdout + result.stderr)[-32768:])
    return result


def _host_mount_path(source):
    if platform.system() == "Windows":
        # Docker Desktop may return a Linux VM path for a Windows bind source.
        match = re.fullmatch(r"/(?:run/desktop/mnt/host|host_mnt)/([A-Za-z])/(.+)", source)
        if match:
            source = f"{match[1]}:/{match[2]}"
    return Path(source)


class DockerRuntime:
    def __init__(self, config: WorkerConfig, *, rebuild=False):
        self.config = config
        self.rebuild = rebuild
        self.prepared_profiles: dict[str, RuntimeProfile] = {}
        self.assigned_devices = None

    def prepare_inference(self, manifest, dependency_sha256, image_digest):
        # The validated immutable image must already be deployed. Inference
        # cannot rebuild or install a missing environment.
        image = _command(["docker", "image", "inspect", image_digest], check=False)
        if image.returncode:
            if "No such image" not in image.stderr and "No such object" not in image.stderr:
                raise RuntimeFailure("ENGINE_ERROR", "暂时无法核对推理运行环境", image.stderr)
            raise RuntimeFailure("IMAGE_MISSING", "平台上已验证的运行环境暂时不可用，模型无法运行。请联系开发人员。")
        return self.prepare(manifest, dependency_sha256, image_digest)

    def prepare(self, manifest, dependency_sha256, pinned_digest):
        profiles = self.config.matching_profiles(manifest, dependency_sha256, pinned_digest)
        if len(profiles) != 1:
            raise RuntimeFailure("ENVIRONMENT_NOT_APPROVED", "依赖校验值、框架、CUDA 或绑定的镜像未匹配到唯一环境。请核对 environment.yml 及 manifest.yml 的 framework、cuda，若无误，请联系开发人员。")
        profile = profiles[0]
        logs = f"Approved offline environment: {profile.id}\n"
        reference = pinned_digest if pinned_digest is not None else profile.image_digest
        image = None if reference is None else _command(["docker", "image", "inspect", reference], check=False)
        if image is None or image.returncode or self.rebuild:
            if profile.build_context is None:
                raise RuntimeFailure(
                    "IMAGE_MISSING",
                    "平台缺少可用镜像，也未配置离线构建目录，无法准备运行环境。请联系开发人员。",
                    image.stderr,
                )
            # Only operator-owned, preapproved Dockerfiles are accepted. Model
            # package Dockerfiles/environment commands never enter this build.
            dockerfile = (profile.build_context / "Dockerfile").read_text(encoding="utf-8")
            bases = re.findall(r"^FROM\s+(\S+)", dockerfile, re.MULTILINE | re.IGNORECASE)
            if not bases or any(not re.fullmatch(r"[^\s]+@sha256:[a-f0-9]{64}", base) for base in bases):
                raise RuntimeFailure("BUILD_POLICY", "平台离线构建所用的基础镜像未固定摘要，无法构建运行环境。请联系开发人员。")
            for base in bases:
                _command(["docker", "image", "inspect", base])
            tag = "rs-approved-build:" + hashlib.sha256((profile.id + dependency_sha256).encode()).hexdigest()[:24]
            built = _command(["docker", "build", "--network", "none", "--pull=false", "--tag", tag, str(profile.build_context)],
                             timeout=self.config.build_timeout_seconds)
            logs += (built.stdout + built.stderr)[-32768:]
            image = _command(["docker", "image", "inspect", tag])
        actual = json.loads(image.stdout)[0]["Id"]
        if reference is not None and actual != reference:
            raise RuntimeFailure("IMAGE_CHANGED", "平台构建的镜像摘要与登记值不符，无法使用该运行环境。请联系开发人员。", logs)
        self.prepared_profiles[actual] = profile
        return actual, logs + "Runtime image verified by immutable ID; model assets excluded."

    def cleanup(self, name):
        existing = _command(["docker", "container", "inspect", name], check=False)
        if existing.returncode:
            if "No such" in existing.stderr:
                return
            raise RuntimeFailure("CLEANUP_FAILED", "系统无法确认验证容器是否存在，未能完成清理。请联系开发人员。", existing.stderr)
        _command(["docker", "rm", "--force", name])

    def engine_id(self):
        result = _command(["docker", "info", "--format", "{{.ID}}"])
        engine = result.stdout.strip()
        if not engine:
            raise RuntimeFailure("ENGINE_ERROR", "容器服务未返回实例标识")
        return engine

    def inspect_inference(self, name, image_digest, workspace, devices, *, container_id=None):
        """Read the original container without stopping it or relying on its logs."""
        result = _command(["docker", "container", "inspect", name], check=False)
        if result.returncode:
            if "No such container" in result.stderr or "No such object" in result.stderr:
                return None
            raise RuntimeFailure("ENGINE_ERROR", "暂时无法核对原推理容器", result.stderr)
        container = json.loads(result.stdout)[0]
        expected_mounts = {
            ("/" + directory, workspace / directory, directory == "output")
            for directory in ("input", "output", "model", "runtime")
        }
        mounts = {
            (mount["Destination"], _host_mount_path(mount["Source"]), mount["RW"])
            for mount in container["Mounts"] if mount["Type"] == "bind"
        }
        requests = container["HostConfig"].get("DeviceRequests") or []
        device_ids = [device for request in requests for device in (request.get("DeviceIDs") or [])]
        if (container["Name"] != "/" + name or container["Image"] != image_digest
                or container_id is not None and container["Id"] != container_id
                or (container["Config"]["Labels"] or {}).get("rs.model-inference") != "true"
                or mounts != expected_mounts or sorted(device_ids) != sorted(devices)):
            raise RuntimeFailure("OWNERSHIP_LOST", "容器与原作业登记的执行环境不一致")
        state = container["State"]
        if not re.fullmatch(r"[a-f0-9]{64}", container["Id"]) or type(state["Status"]) is not str or (
                state["Status"] == "exited"
                and (type(state["ExitCode"]) is not int or type(state["OOMKilled"]) is not bool)):
            raise RuntimeFailure("ENGINE_ERROR", "容器服务返回的状态无法核验")
        return {**state, "container_id": container["Id"]}

    def remove_inference(self, container_id, *, force=False):
        # Docker must reject removal if the original container started in the meantime.
        options = ["--force"] if force else []
        _command(["docker", "rm", *options, container_id])

    def recover_inference_report(self, manifest, workspace, gpu_count):
        inputs = [workspace / "input" / f"{index}.tif" for index in range(manifest.inputs)]
        with rasterio.open(inputs[0]) as source:
            limit = min(self.config.max_output_mb * 1024 * 1024, source.width * source.height + 16777216)
        report = self._check_output(manifest, inputs, workspace / "output" / "mask.tif", limit=limit, business=True)
        report["gpu_count"] = gpu_count
        return report

    @staticmethod
    def check_exit(manifest, state):
        if state["OOMKilled"]:
            raise RuntimeFailure("OOM", "验证时内存不足。请检查模型内存占用和 manifest.yml 中的 resources.memory_mb、batch_size、tile_size。")
        if state["ExitCode"] != 0:
            if manifest.inputs == 2 and state["ExitCode"] in PAIRED_INPUT_EXIT_ERRORS:
                raise RuntimeFailure(*PAIRED_INPUT_EXIT_ERRORS[state["ExitCode"]])
            raise RuntimeFailure(
                "NONZERO_EXIT",
                f'模型验证异常退出（退出码 {state["ExitCode"]}）。'
                '请结合“查看排查信息”中的错误详情定位原因。',
            )

    def check_resource_policy(self, manifest: ModelManifest) -> None:
        config = self.config
        resources = manifest.resources
        if (resources.cpu_cores > config.max_cpu_cores or resources.memory_mb > config.max_memory_mb
                or resources.gpu_count > config.max_gpu_count):
            raise RuntimeFailure("RESOURCE_POLICY", "模型申请的资源超出平台上限。请核对 manifest.yml 中 resources 的 cpu_cores、memory_mb 和 gpu_count。")

    def validate(self, manifest, image_digest, workspace, name, *, source_path=None, source_paths=None,
                 cleanup_on_exit=True, on_inference_started: Callable[[], None] | None = None,
                 on_container_created: Callable[[str], None] | None = None,
                 on_output_check_started: Callable[[], None] | None = None,
                 check_stopped: Callable[[], None] | None = None):
        self.check_resource_policy(manifest)
        config = self.config
        resources = manifest.resources
        profile = self.prepared_profiles[image_digest]
        input_dir, output_dir, runtime = workspace / "input", workspace / "output", workspace / "runtime"
        for directory in (input_dir, output_dir, runtime):
            directory.mkdir()
            directory.chmod(0o777 if directory == output_dir else 0o755)
        for relative in ("rs_runner/__init__.py", "rs_runner/alignment.py", "schemas/model/manifest.py",
                         "schemas/model/classification.py", "model_worker/container_entry.py"):
            target = runtime / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / relative, target)
        if source_path is not None:
            if source_paths is not None:
                raise ValueError("平台同时传入了 source_path 和 source_paths，验证时只能指定其中一项。请联系开发人员。")
            source_paths = (source_path,)
        if source_paths is None:
            inputs = self._inputs(manifest, input_dir)
        else:
            if len(source_paths) != manifest.inputs:
                raise ValueError(input_count_error_message(manifest.inputs))
            inputs = []
            for index, supplied in enumerate(source_paths):
                target = input_dir / f"{index}.tif"
                shutil.copyfile(supplied, target)
                target.chmod(0o644)
                sidecar = supplied.with_name(supplied.name + ".msk")
                if sidecar.is_file():
                    target_mask = target.with_name(target.name + ".msk")
                    shutil.copyfile(sidecar, target_mask)
                    target_mask.chmod(0o644)
                inputs.append(target)
        devices = self._gpu_devices(profile, resources.gpu_count) if self.assigned_devices is None else self.assigned_devices
        label = "rs.model-validation=true" if source_paths is None else "rs.model-inference=true"
        # Business outputs can exceed the tiny validation fixture limit.
        output_limit = 16777216
        if source_paths is not None:
            with rasterio.open(inputs[0]) as source:
                output_limit = min(config.max_output_mb * 1024 * 1024, source.width * source.height + 16777216)
        file_limit = output_limit if manifest.alignment is None else config.max_output_mb * 1024 * 1024
        options = ["docker", "create", "--name", name, "--label", label,
                   "--user", "65534:65534", "--network", "none", "--read-only", "--cap-drop", "ALL",
                   "--security-opt", "no-new-privileges", "--cpus", str(resources.cpu_cores),
                   "--memory", f"{resources.memory_mb}m", "--memory-swap", f"{resources.memory_mb}m",
                   "--shm-size", f"{config.shm_mb}m", "--pids-limit", str(config.pids_limit),
                   "--ulimit", f"fsize={file_limit}:{file_limit}", "--ulimit", "nofile=256:256",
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
        if on_inference_started is not None:
            options += ["--env", "RS_REPORT_INFERENCE_STARTED=1"]
        options += ["--entrypoint", "python", image_digest, "-u", "/runtime/model_worker/container_entry.py"]
        if check_stopped is not None:
            check_stopped()
        created = _command(options)
        deadline = time.monotonic() + config.timeout_seconds
        try:
            if on_container_created is not None:
                container_id = created.stdout.strip()
                if not re.fullmatch(r"[a-f0-9]{64}", container_id):
                    raise RuntimeFailure("ENGINE_ERROR", "容器服务未返回有效的原执行实例标识")
                on_container_created(container_id)
            _command(["docker", "start", name])
            while True:
                if check_stopped is not None:
                    check_stopped()
                try:
                    state = json.loads(_command(["docker", "inspect", name]).stdout)[0]["State"]
                    running = state["Running"]
                    if type(running) is not bool:
                        raise ValueError("Docker Running")
                except (ValueError, KeyError, TypeError, IndexError) as error:
                    raise RuntimeFailure("ENGINE_ERROR", "容器服务返回的运行状态无法核验") from error
                if on_inference_started is not None:
                    try:
                        marker = (output_dir / INFERENCE_STARTED_MARKER).lstat()
                    except FileNotFoundError:
                        pass
                    else:
                        if stat.S_ISREG(marker.st_mode) and marker.st_size == 0:
                            on_inference_started()
                            on_inference_started = None
                if not running:
                    break
                if time.monotonic() >= deadline:
                    raise RuntimeFailure("TIMEOUT", "模型验证超时。请检查 load()、predict() 的耗时，启用对齐时还需检查 align_pair()。")
                time.sleep(0.2)
            self.check_exit(manifest, state)
            if on_output_check_started is not None:
                on_output_check_started()
            report = self._check_output(manifest, inputs, output_dir / "mask.tif", limit=output_limit,
                                        business=source_paths is not None)
            report["gpu_count"] = len(devices)
            return report, self._logs(name)
        except RuntimeFailure as error:
            if error.code == "STOP_REQUESTED":
                raise
            try:
                error.logs = (error.logs + "\n" + self._logs(name))[-32768:]
                if error.code == ALIGNMENT_VALIDATION_FAILED:
                    error.alignment_diagnostic = _alignment_diagnostic(error.logs)
            except (OSError, RuntimeFailure):
                # Diagnostics may be unavailable when the engine stops responding.
                pass
            raise
        finally:
            if cleanup_on_exit:
                self.cleanup(name)

    @staticmethod
    def _logs(name):
        result = _command(["docker", "logs", "--tail", "150", name], check=False)
        return (result.stdout + "\n" + result.stderr)[-32768:]

    @staticmethod
    def _inputs(manifest, directory):
        paths = []
        for index in range(manifest.inputs):
            path = directory / f"{index}.tif"
            count = max(manifest.input_bands)
            data = np.full((count, 7, 9), index + 1, dtype=manifest.input_dtype)
            transform = from_origin(500000, 3200000, 0.8, 0.8)
            if manifest.alignment is not None:
                transform = from_origin(500002, 3200000, 2, 2) if index else from_origin(500000, 3200000, 1, 1)
            with rasterio.open(path, "w", driver="GTiff", width=9, height=7, count=count,
                               dtype=manifest.input_dtype, crs="EPSG:4528", nodata=0,
                               transform=transform) as dataset:
                if index and manifest.alignment is not None:
                    data[:, 1, 1] = 0
                else:
                    data[:, 1, 2] = 0
                    if index:
                        data[:, 5, 7] = 0
                dataset.write(data)
            paths.append(path)
        return paths

    @staticmethod
    def _check_output(manifest, inputs, path, *, limit=16 * 1024 * 1024, business=False):
        if not path.is_file() or path.is_symlink():
            raise RuntimeFailure("OUTPUT_MISSING", "验证未生成可用的 mask.tif（GeoTIFF）。请核对 predict() 的返回值和本次验证详情。")
        if path.stat().st_size > limit:
            raise RuntimeFailure("OUTPUT_INVALID", "验证生成的 mask.tif 超过 16 MiB 上限，请核对输出尺寸、波段数和数据类型。")
        try:
            with ExitStack() as stack:
                sources = [stack.enter_context(rasterio.open(item)) for item in inputs]
                output = stack.enter_context(rasterio.open(path))
                first = sources[0]
                grid = RasterGrid(first.width, first.height, first.crs, first.transform)
                if ((output.driver, output.width, output.height, output.transform, output.count, output.dtypes, output.nodata) != (
                        "GTiff", first.width, first.height, first.transform, 1, ("uint8",), 255)
                        or not crs_matches_grid(output.crs, grid)):
                    message = (
                        "请核对 mask.tif。它须为单波段 uint8 GeoTIFF，nodata 为 255，"
                        "CRS、transform 和宽高须与第一幅输入影像一致。"
                    )
                    if business:
                        raise RuntimeFailure("SPATIAL_METADATA_MISMATCH", message)
                    raise ValueError(message)
                histogram, valid_pixels = {}, 0
                after_valid = None
                if manifest.alignment is not None:
                    after_valid = stack.enter_context(after_validity_on_first_grid(first, sources[1], manifest.input_bands, path.parent))
                for _, window in first.block_windows(1):
                    if after_valid is None:
                        valid = np.logical_and.reduce([band_validity(source, manifest.input_bands, window) for source in sources])
                    else:
                        valid = band_validity(first, manifest.input_bands, window) & after_valid(window)
                    data = output.read(1, window=window)
                    if np.any((data != 255) & (data >= len(manifest.classes))):
                        if business:
                            raise RuntimeFailure("CLASS_OUT_OF_RANGE", "输出类别编号超出 classes 的范围，请核对 predict() 的通道顺序和 manifest.yml 中的 class_mapping。255 仅表示无效像元。")
                        raise ValueError("输出类别编号或有效区域不符。请核对 classes 和 class_mapping，有效像元须使用已声明的类别编号，无效像元填 255。")
                    if not np.array_equal(data != 255, valid) or (
                            after_valid is not None and not np.array_equal(output.read_masks(1, window=window) > 0, valid)):
                        raise ValueError("输出有效区域不符。请核对 input_bands 对应的掩膜，只保留各输入影像所选波段都有效的像元，其余填 255。")
                    classes, counts = np.unique(data, return_counts=True)
                    for class_id, count in zip(classes, counts):
                        key = str(class_id)
                        histogram[key] = histogram.get(key, 0) + int(count)
                    valid_pixels += int(valid.sum())
                report = {"inputs": len(inputs), "valid_pixels": valid_pixels, "histogram": histogram,
                          "shape": [output.height, output.width], "crs": str(output.crs), "transform": list(output.transform)[:6]}
                if after_valid is not None:
                    report["pixel_size"] = list(output.res)
                return report
        except RuntimeFailure:
            raise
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
            raise RuntimeFailure("GPU_UNAVAILABLE", "符合架构、驱动和空闲显存要求的 GPU 数量不足。请稍后点“重新验证”，若仍不足，请联系开发人员。")
        return [uuid for _, uuid in sorted(eligible, reverse=True)[:count]]

    def gpu_candidates(self, manifest, image_digest):
        profile = self.prepared_profiles[image_digest]
        # Query all eligible devices; the DB pool, shared with build workers,
        # owns mutual exclusion. Physical ordinals are never persisted.
        result = _command(["nvidia-smi", "--query-gpu=uuid,compute_cap,driver_version,memory.free", "--format=csv,noheader,nounits"])
        return self._profile_devices(profile, result.stdout)

    def gpu_queue_profiles(self) -> list[WorkerGpuProfile]:
        config = self.config
        if not config.max_gpu_count:
            return []
        result = _command(["nvidia-smi", "--query-gpu=uuid,compute_cap,driver_version,memory.total",
                           "--format=csv,noheader,nounits"])
        profiles: list[WorkerGpuProfile] = []
        for profile in config.profiles:
            devices = self._profile_devices(profile, result.stdout)
            # A profile without a device still participates in exact environment matching.
            profiles.append({
                "framework": profile.framework.model_dump(), "cuda": profile.cuda,
                "dependency_sha256": profile.dependency_sha256, "image_digest": profile.image_digest,
                "devices": devices, "max_gpu_count": config.max_gpu_count,
                "max_cpu_cores": config.max_cpu_cores, "max_memory_mb": config.max_memory_mb,
            })
        return profiles

    @staticmethod
    def _profile_devices(profile: RuntimeProfile, inventory: str) -> list[str]:
        minimum = tuple(map(int, profile.minimum_driver[platform.system()].split(".")))
        return [uuid.strip() for uuid, capability, driver, memory in csv.reader(inventory.splitlines(), skipinitialspace=True)
                if "sm_" + capability.strip().replace(".", "") in profile.architectures
                and tuple(map(int, driver.strip().split("."))) >= minimum and int(memory.strip()) >= profile.minimum_free_mb]
