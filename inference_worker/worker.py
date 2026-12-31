"""Run inference containers and manage their local inputs, outputs and workspaces."""
import errno
import logging
from pathlib import Path
import shutil
from typing import Literal

import numpy as np
import rasterio

from model_worker.gpu_queue import GpuPool
from model_worker.runtime import RuntimeFailure, materialize_assets, run_blocking
from rs_runner import INFERENCE_STARTED_MARKER
from services.binary_change.artifacts import BinaryArtifactError, binary_artifact_path, persist_binary_artifact, reuse_binary_artifact
from services.binary_change.artifacts import binary_storage_root as configured_binary_storage_root
from services.binary_change.repair_artifacts import (
    BinaryRepairArtifactError, cleanup_binary_repair_stage, prepare_binary_repair,
)
from services.image.source_files import external_mask_path
from services.identification.generation import read_spatial_metadata
from services.inference.errors import FAILURE_MESSAGES
from services.inference.execution import InferenceExecution
from utils.content_hash import resolve_content_sha256
from utils.gis.classification_area import summarize_classification_area_m2
from utils.gis.classification_result_lock import classification_result_lock
from utils.gis.classification_storage import (
    AtomicClassificationWriter, RasterGrid, StoredClassification, stored_classification_validation_error,
)
from utils.web.errors import CLASSIFICATION_AREA_ERROR_MESSAGE


logger = logging.getLogger(__name__)
StagingCleanup = Literal["worker", "attempt", "published", "stopped"]


class InferenceWorker:
    def __init__(self, sessions, store, runtime, work_root, storage_root, *, gpu_pool=None, binary_storage_root=None):
        self.store, self.runtime = store, runtime
        self.work_root, self.storage_root = Path(work_root).resolve(), Path(storage_root).resolve()
        if binary_storage_root is None:
            binary_storage_root = configured_binary_storage_root()
        self.binary_storage_root = Path(binary_storage_root).resolve()
        self.work_root.mkdir(parents=True, exist_ok=True)
        if gpu_pool is None:
            gpu_pool = GpuPool(sessions)
        self.execution = InferenceExecution(sessions, self, gpu_pool, GpuPool(sessions))

    @property
    def worker_id(self):
        return self.execution.worker_id

    async def recover(self):
        await self.execution.recover()

    async def run_once(self):
        return await self.execution.run_once()

    async def prepare(self, version, manifest):
        digest, _ = await run_blocking(self.runtime.prepare_inference, manifest, version.dependency_sha256, version.image_digest)
        candidates = await run_blocking(self.runtime.gpu_candidates, manifest, digest) if manifest.resources.gpu_count else []
        return digest, candidates

    async def runtime_identity(self):
        engine_id = getattr(self.runtime, "engine_id", None)
        if engine_id is None:
            return None
        return {"engine_id": await run_blocking(engine_id), "work_root": str(self.work_root)}

    async def inspect_attempt(self, job, version):
        if job.container_name is not None:
            self._workspace(job.container_name)
        if job.runtime_identity is not None:
            actual = await self.runtime_identity()
            if actual != {key: job.runtime_identity[key] for key in ("engine_id", "work_root")}:
                raise RuntimeFailure("OWNERSHIP_LOST", "推理服务的容器或工作目录与原作业不一致")
        inspect = getattr(self.runtime, "inspect_inference", None)
        if inspect is None or job.container_name is None:
            return None
        container_id = job.runtime_identity.get("container_id") if job.runtime_identity is not None else None
        return await run_blocking(inspect, job.container_name, version.image_digest,
                                  self.work_root / job.container_name, job.gpu_devices, container_id=container_id)

    def inference_started(self, name):
        return (self.work_root / name / "output" / INFERENCE_STARTED_MARKER).is_file()

    async def recover_report(self, job, row, manifest):
        workspace = self.work_root / job.container_name
        return await run_blocking(self._recover_report, job, row, manifest, workspace)

    def _recover_report(self, job, row, manifest, workspace):
        if job.binary_result_id is None and job.binary_repair_id is None:
            hashes = [(row.image_content_sha256, row.inference_parameters.get("mask_sha256"))]
        else:
            hashes = [(item["sha256"], item["mask_sha256"]) for item in row.inputs]
        for index, (expected, expected_mask) in enumerate(hashes):
            path = workspace / "input" / f"{index}.tif"
            if path.is_symlink() or resolve_content_sha256(path).sha256 != expected:
                raise RuntimeFailure("INPUT_CHANGED", FAILURE_MESSAGES["INPUT_CHANGED"])
            mask = external_mask_path(path)
            if mask.is_symlink() or (mask.is_file() != (expected_mask is not None)):
                raise RuntimeFailure("INPUT_CHANGED", FAILURE_MESSAGES["INPUT_CHANGED"])
            if expected_mask is not None and resolve_content_sha256(mask).sha256 != expected_mask:
                raise RuntimeFailure("INPUT_CHANGED", FAILURE_MESSAGES["INPUT_CHANGED"])
        return self.runtime.recover_inference_report(manifest, workspace, len(job.gpu_devices))

    async def output_sha256(self, name):
        path = self.work_root / name / "output" / "mask.tif"
        if path.is_symlink():
            raise RuntimeFailure("OWNERSHIP_LOST", "原推理输出指向了其他文件")
        return (await run_blocking(resolve_content_sha256, path)).sha256

    def check_container_exit(self, manifest, state):
        self.runtime.check_exit(manifest, state)

    async def remove_inspected_container(self, container_id, *, force=False):
        await run_blocking(self.runtime.remove_inference, container_id, force=force)

    async def stop_attempt(self, job, version):
        if job.container_name is None:
            return
        if getattr(self.runtime, "inspect_inference", None) is None:
            await self.cleanup_container(job.container_name)
        else:
            state = await self.inspect_attempt(job, version)
            if state is not None:
                await self.remove_inspected_container(state["container_id"], force=True)
                if await self.inspect_attempt(job, version) is not None:
                    raise RuntimeFailure("CLEANUP_FAILED", "原推理容器仍存在，正在核对资源释放")
            elif job.runtime_identity is None:
                raise RuntimeFailure("OWNERSHIP_LOST", "原推理缺少可核验的容器服务标识")
        if job.binary_repair_id is not None:
            await self.remove_binary_repair_staging(job.container_name)
        else:
            await self.remove_output_staging(job.container_name, job.result_id, job.binary_result_id, scope="stopped")
        await self.remove_workspace(job.container_name)

    def assign_devices(self, devices):
        self.runtime.assigned_devices = devices

    async def materialize(self, version, name):
        workspace = self.work_root / name
        await run_blocking(materialize_assets, self.store, version, workspace)
        return workspace

    async def predict_binary(self, manifest, digest, workspace, name, inputs, **runtime_callbacks):
        sources = await run_blocking(self._stage_binary_inputs, workspace, inputs)
        report, _ = await run_blocking(
            self.runtime.validate, manifest, digest, workspace, name, source_paths=sources, cleanup_on_exit=False,
            **runtime_callbacks,
        )
        return report

    async def predict_classification(
        self, manifest, digest, workspace, name, image_path, sha256, *, mask_sha256=None, **runtime_callbacks,
    ):
        source = workspace / "source.tif"
        await run_blocking(self._stage_input, Path(image_path), source, sha256, mask_sha256)
        report, _ = await run_blocking(
            self.runtime.validate, manifest, digest, workspace, name, source_path=source, cleanup_on_exit=False,
            **runtime_callbacks,
        )
        return report

    async def publish_binary(self, workspace, result_id, report):
        return await run_blocking(self._publish_binary, workspace, result_id, report)

    def _publish_binary(self, workspace, result_id, report):
        source = workspace / "output" / "mask.tif"
        target = binary_artifact_path(self.binary_storage_root, result_id)
        if target.parent.is_symlink():
            raise RuntimeFailure("OWNERSHIP_LOST", "二值成果目录指向了其他位置")
        for path in target.parent.glob(f".{workspace.name}.*.tmp"):
            shutil.rmtree(path)
        if target.exists() or target.is_symlink():
            try:
                return reuse_binary_artifact(source, target, report=report)
            except BinaryArtifactError as error:
                raise RuntimeFailure("OWNERSHIP_LOST", "已有二值成果无法与原推理输出对应") from error
        stage = self._output_staging(target.parent, workspace.name)
        return persist_binary_artifact(source, stage.parent, stage.name, report=report)

    async def promote_binary(self, name, result_id):
        target = binary_artifact_path(self.binary_storage_root, result_id)
        stage = self._output_staging(target.parent, name)
        staged = binary_artifact_path(stage.parent, stage.name)
        if staged.is_file():
            await run_blocking(self._promote_output, staged.parent, target.parent, name, allow_empty=True)

    async def prepare_binary_repair(self, workspace, result_id, report, expected):
        source = workspace / "output" / "mask.tif"
        target = binary_artifact_path(self.binary_storage_root, result_id)
        try:
            return await run_blocking(prepare_binary_repair, source, target, attempt_name=workspace.name,
                                      expected=expected, report=report)
        except OSError as error:
            raise BinaryRepairArtifactError("BINARY_REPAIR_RECHECK", "修复文件暂时无法读写，请重新核对") from error

    async def remove_binary_repair_staging(self, name):
        self._workspace(name)
        await run_blocking(cleanup_binary_repair_stage, self.binary_storage_root, name)

    @classmethod
    def _stage_binary_inputs(cls, workspace, snapshots):
        sources = []
        for index, snapshot in enumerate(snapshots):
            staged = workspace / f"source-{index}.tif"
            cls._stage_input(Path(snapshot["path"]), staged, snapshot["sha256"], snapshot["mask_sha256"])
            sources.append(staged)
        return tuple(sources)

    @staticmethod
    def _stage_input(path, staged, sha256, mask_sha256):
        files = [(path, staged, sha256)]
        if mask_sha256 is not None:
            files.append((external_mask_path(path), external_mask_path(staged), mask_sha256))
        for original, target, expected in files:
            try:
                shutil.copyfile(original, target)
            except FileNotFoundError as error:
                raise RuntimeFailure("INPUT_CHANGED", FAILURE_MESSAGES["INPUT_CHANGED"]) from error
            if resolve_content_sha256(target).sha256 != expected:
                raise RuntimeFailure("INPUT_CHANGED", FAILURE_MESSAGES["INPUT_CHANGED"])

    async def publish_classification(self, workspace, result_id, *, keep_classes=None, keep_valid_mask=None, known_areas=None):
        stored, metadata = await run_blocking(self._publish, workspace, result_id, keep_classes, keep_valid_mask)
        if known_areas is not None:
            return stored, metadata, known_areas, None
        try:
            areas = await run_blocking(summarize_classification_area_m2, stored.classes_path, stored.valid_mask_path)
        except Exception:
            logger.exception("分类面积统计失败 result=%s", result_id)
            return stored, metadata, None, CLASSIFICATION_AREA_ERROR_MESSAGE
        return stored, metadata, areas, None

    def _publish(self, workspace, result_id, keep_classes=None, keep_valid_mask=None):
        with rasterio.open(workspace / "output" / "mask.tif") as source:
            metadata = read_spatial_metadata(source)
            grid = RasterGrid(source.width, source.height, source.crs, source.transform)
            directory = self.storage_root / result_id
            temporary = self.storage_root / f".{result_id}.{workspace.name}.tmp"
            if temporary.exists():
                shutil.rmtree(temporary)
            if directory.exists() or directory.is_symlink():
                with classification_result_lock(directory):
                    stored = StoredClassification(
                        directory, Path(keep_classes) if keep_classes else directory / "classes.tif",
                        Path(keep_valid_mask) if keep_valid_mask else directory / "valid_mask.tif",
                    )
                    if (directory.is_symlink() or stored.classes_path.is_symlink() or stored.valid_mask_path.is_symlink()
                            or stored_classification_validation_error(stored, grid) is not None):
                        raise RuntimeFailure("OWNERSHIP_LOST", "已落盘分类成果无法核验")
                    with rasterio.open(stored.classes_path) as classes, rasterio.open(stored.valid_mask_path) as mask:
                        for _, window in source.block_windows(1):
                            pixels = source.read(1, window=window)
                            if (keep_classes is None and not np.array_equal(classes.read(1, window=window), np.where(pixels == 255, 0, pixels))
                                    or keep_valid_mask is None and not np.array_equal(mask.read(1, window=window), pixels != 255)):
                                raise RuntimeFailure("OWNERSHIP_LOST", "已落盘分类成果与原推理产物不一致")
                return stored, metadata
            stage = self._output_staging(directory, workspace.name)
            for abandoned in (stage, self._classification_staging_temp(stage)):
                if abandoned.exists():
                    shutil.rmtree(abandoned)
            with AtomicClassificationWriter(stage.parent, stage.name, grid,
                                            keep_classes=keep_classes, keep_valid_mask=keep_valid_mask,
                                            attempt_name="prepare") as writer:
                for _, window in source.block_windows(1):
                    data = source.read(1, window=window)
                    writer.write(window, np.where(data == 255, 0, data), (data != 255).astype(np.uint8))
                stored = writer.finalize()
        return stored, metadata

    async def promote_classification(self, name, stored, result_id):
        destination = self.storage_root / result_id
        if stored.directory == destination:
            return stored
        await run_blocking(self._promote_output, stored.directory, destination, name)
        return StoredClassification(
            destination,
            destination / stored.classes_path.name if stored.classes_path.parent == stored.directory else stored.classes_path,
            destination / stored.valid_mask_path.name if stored.valid_mask_path.parent == stored.directory else stored.valid_mask_path,
        )

    def _output_staging(self, directory, name):
        return self._output_staging_root(directory, name) / self.worker_id[:8]

    @staticmethod
    def _output_staging_root(directory, name):
        return directory.parent / f".{name}.stage"

    @staticmethod
    def _classification_staging_temp(stage):
        return stage.parent / f".{stage.name}.prepare.tmp"

    @staticmethod
    def _promote_output(staged, destination, name, *, allow_empty=False):
        if destination.is_symlink():
            raise RuntimeFailure("OWNERSHIP_LOST", "成果目录指向了其他位置")
        if destination.exists():
            if not allow_empty or any(destination.iterdir()):
                raise RuntimeFailure("OWNERSHIP_LOST", "已出现其他成果，等待核对原产物")
            destination.rmdir()
        # Mark the directory before its atomic rename so recovery can identify
        # this attempt's files even after a crash before the database commit.
        (staged / f".pending-{name}").touch(exist_ok=False)
        staged.rename(destination)

    async def remove_output_staging(self, name, result_id, binary_result_id, *, scope: StagingCleanup = "worker"):
        await run_blocking(self._remove_output_staging, name, result_id, binary_result_id, scope=scope)

    def _remove_output_staging(self, name, result_id, binary_result_id, *, scope: StagingCleanup):
        self._workspace(name)
        target = (binary_artifact_path(self.binary_storage_root, binary_result_id).parent
                  if binary_result_id is not None else self.storage_root / result_id)
        root = self._output_staging_root(target, name)
        if scope != "worker":
            if root.exists():
                shutil.rmtree(root)
            marker = target / f".pending-{name}"
            if scope in ("published", "stopped") and not target.is_symlink() and marker.is_file() and not marker.is_symlink():
                if scope == "stopped":
                    shutil.rmtree(target)
                else:
                    marker.unlink()
        else:
            stage = self._output_staging(target, name)
            stages = (stage, self._classification_staging_temp(stage)) if binary_result_id is None else (stage,)
            for temporary in stages:
                if temporary.exists():
                    shutil.rmtree(temporary)
            try:
                root.rmdir()
            except OSError as error:
                if error.errno not in (errno.ENOENT, errno.ENOTEMPTY, errno.EEXIST):
                    raise

    async def cleanup_container(self, name):
        await run_blocking(self.runtime.cleanup, name)

    async def remove_workspace(self, name):
        await run_blocking(self._remove_workspace, name)

    async def cleanup(self, name):
        await run_blocking(self._cleanup, name)

    def _remove_workspace(self, name):
        path = self._workspace(name)
        if path.exists():
            shutil.rmtree(path)

    def _workspace(self, name):
        path = self.work_root / name
        if path.parent != self.work_root or not name.startswith("rs-infer-") or path.is_symlink():
            raise RuntimeFailure("OWNERSHIP_LOST", "原推理工作目录与作业登记不一致")
        return path

    def _cleanup(self, name):
        if name is not None:
            self.runtime.cleanup(name)
            self._remove_workspace(name)
