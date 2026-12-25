"""Run inference containers and manage their local inputs, outputs and workspaces."""
from contextlib import nullcontext
import logging
from pathlib import Path
import shutil

import numpy as np
import rasterio

from model_worker.gpu_queue import GpuPool
from model_worker.runtime import RuntimeFailure, materialize_assets, run_blocking
from services.binary_change.artifacts import persist_binary_artifact
from services.binary_change.artifacts import binary_storage_root as configured_binary_storage_root
from services.identification.generation import read_spatial_metadata
from services.inference.errors import FAILURE_MESSAGES
from services.inference.execution import InferenceExecution
from utils.content_hash import resolve_content_sha256
from utils.gis.classification_area import summarize_classification_area_m2
from utils.gis.classification_result_lock import classification_result_lock
from utils.gis.classification_storage import AtomicClassificationWriter, RasterGrid
from utils.web.errors import CLASSIFICATION_AREA_ERROR_MESSAGE


logger = logging.getLogger(__name__)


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

    async def recover(self):
        await self.execution.recover()

    async def run_once(self):
        return await self.execution.run_once()

    async def prepare(self, version, manifest):
        digest, _ = await run_blocking(self.runtime.prepare_inference, manifest, version.dependency_sha256, version.image_digest)
        candidates = await run_blocking(self.runtime.gpu_candidates, manifest, digest) if manifest.resources.gpu_count else []
        return digest, candidates

    def assign_devices(self, devices):
        self.runtime.assigned_devices = devices

    async def materialize(self, version, name):
        workspace = self.work_root / name
        await run_blocking(materialize_assets, self.store, version, workspace)
        return workspace

    async def predict_binary(self, manifest, digest, workspace, name, inputs):
        sources = await run_blocking(self._stage_binary_inputs, workspace, inputs)
        report, _ = await run_blocking(
            self.runtime.validate, manifest, digest, workspace, name, source_paths=sources, cleanup_on_exit=False,
        )
        return report

    async def predict_classification(self, manifest, digest, workspace, name, image_path, sha256, *, on_inference_started):
        source = workspace / "source.tif"
        await run_blocking(shutil.copyfile, image_path, source)
        actual = await run_blocking(resolve_content_sha256, source)
        if actual.sha256 != sha256:
            raise RuntimeFailure("INPUT_CHANGED", FAILURE_MESSAGES["INPUT_CHANGED"])
        report, _ = await run_blocking(
            self.runtime.validate, manifest, digest, workspace, name, source_path=source, cleanup_on_exit=False,
            on_inference_started=on_inference_started,
        )
        return report

    async def publish_binary(self, workspace, result_id, report):
        return await run_blocking(
            persist_binary_artifact, workspace / "output" / "mask.tif", self.binary_storage_root, result_id, report=report,
        )

    @staticmethod
    def _stage_binary_inputs(workspace, snapshots):
        sources = []
        for index, snapshot in enumerate(snapshots):
            path = Path(snapshot["path"])
            staged = workspace / f"source-{index}.tif"
            files = [(path, staged, snapshot["sha256"])]
            if snapshot["mask_sha256"] is not None:
                files.append((path.with_name(path.name + ".msk"), staged.with_name(staged.name + ".msk"),
                              snapshot["mask_sha256"]))
            for original, target, sha256 in files:
                try:
                    shutil.copyfile(original, target)
                except FileNotFoundError as error:
                    raise RuntimeFailure("INPUT_CHANGED", FAILURE_MESSAGES["INPUT_CHANGED"]) from error
                if resolve_content_sha256(target).sha256 != sha256:
                    raise RuntimeFailure("INPUT_CHANGED", FAILURE_MESSAGES["INPUT_CHANGED"])
            sources.append(staged)
        return tuple(sources)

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
            with AtomicClassificationWriter(self.storage_root, result_id, grid,
                                            keep_classes=keep_classes, keep_valid_mask=keep_valid_mask) as writer:
                for _, window in source.block_windows(1):
                    data = source.read(1, window=window)
                    writer.write(window, np.where(data == 255, 0, data), (data != 255).astype(np.uint8))
                stored = writer.finalize()
        return stored, metadata

    async def cleanup_container(self, name):
        await run_blocking(self.runtime.cleanup, name)

    async def remove_workspace(self, name):
        await run_blocking(self._remove_workspace, name)

    async def remove_result(self, result_id, *, binary=False):
        await run_blocking(self._remove_result, result_id, binary=binary)

    async def cleanup(self, name):
        await run_blocking(self._cleanup, name)

    def _remove_workspace(self, name):
        path = self.work_root / name
        if path.exists():
            shutil.rmtree(path)

    def _remove_result(self, result_id, *, binary=False):
        root = self.binary_storage_root if binary else self.storage_root
        final = root / result_id
        with nullcontext() if binary else classification_result_lock(final):
            if final.exists():
                shutil.rmtree(final)
        for path in root.glob(f".{result_id}.*.tmp"):
            if path.exists():
                shutil.rmtree(path)

    def _cleanup(self, name):
        if name is not None:
            self.runtime.cleanup(name)
            self._remove_workspace(name)
