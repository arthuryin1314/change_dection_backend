"""Shared requests, input pair and controlled runtime for binary change tests."""

import shutil
from threading import Event

import numpy as np
import rasterio

from tests.support.model_package_fixtures import change_manifest
from tests.support.inference import Containers
from tests.support.worker_fixtures import GPU_IMAGE, zipped


TASKS = "/api/binary-change-tasks"


def pair(env):
    after = env.root / "after.tif"
    shutil.copyfile(env.source, after)
    with rasterio.open(after, "r+") as image:
        pixels = image.read()
        pixels[:, 0, 0] = 7
        pixels[:, 3, 4] = 0
        image.write(pixels)
    with env.connection.cursor() as cursor:
        cursor.execute("UPDATE images SET capture_date='2025-01-01' WHERE id=%s", (env.image_id,))
        cursor.execute(
            "INSERT INTO images (user_id,image_name,img_path,capture_date) "
            "VALUES (%s,'后期',%s,'2025-01-01') RETURNING id",
            (env.user.id, str(after)),
        )
        after_id = cursor.fetchone()[0]
    return {"before_image_id": env.image_id, "after_image_id": after_id}


def register_binary(env, *, version="1.0.0", threshold=0.25, weight=b"first", model_id=None):
    manifest = change_manifest(version=version, threshold=threshold, alignment="first-grid-nearest/v1")
    package = zipped(manifest, {"adapter.py": b"fixture", "weights/model.pth": weight, "config.json": b"{}"})
    response = env.client.post(
        "/api/models/upload", data={"model_name": "二值检测"} if model_id is None else {"model_id": model_id},
        files={"file": ("change.zip", package, "application/zip")},
    )
    assert response.status_code == 200, response.text
    model = response.json()["data"]
    with env.connection.cursor() as cursor:
        cursor.execute(
            "UPDATE system_model_versions SET status='AVAILABLE', image_digest=%s WHERE id=%s",
            (GPU_IMAGE, model["version_id"]),
        )
    if model_id is None:
        path = f'/api/models/{model["model_id"]}/versions/{model["version_id"]}/production'
        response = env.client.post(path)
        assert response.status_code == 200, response.text
    return model


def submit(env, request, code=202):
    response = env.client.post(TASKS, json=request)
    assert response.status_code == code, response.text
    return response.json()["data"]


class BinaryContainers(Containers):
    def __init__(self):
        super().__init__()
        self.observed = []
        self.cleanup_started, self.cleanup_release = Event(), Event()
        self.cleanup_release.set()
        self.fail_cleanup = False

    def validate(self, manifest, image_digest, workspace, name, *, source_paths, cleanup_on_exit):
        from model_worker.runtime import RuntimeFailure

        assert not cleanup_on_exit
        weight = (workspace / "model" / "weights" / "model.pth").read_bytes()
        with rasterio.open(source_paths[0]) as first, rasterio.open(source_paths[1]) as after:
            self.observed.append((weight, manifest.threshold, first.read(1)[0, 0], after.read(1)[0, 0]))
            self.started.set()
            assert self.release.wait(10), "测试未释放容器"
            if self.failure is not None:
                raise RuntimeFailure(self.failure, "受控容器失败")
            valid = (first.read_masks() > 0).all(axis=0) & (after.read_masks() > 0).all(axis=0)
            output = workspace / "output"
            output.mkdir()
            profile = first.profile.copy()
            profile.update(count=1, nodata=255)
            with rasterio.open(output / "mask.tif", "w", **profile) as target:
                probability = {b"first": 0.5, b"second": 0.75}[weight]
                target.write(np.where(valid, int(probability >= manifest.threshold), 255).astype(np.uint8), 1)
            return {
                "shape": [first.height, first.width], "crs": str(first.crs),
                "transform": list(first.transform)[:6], "valid_pixels": int(valid.sum()),
                "histogram": {str(int(probability >= manifest.threshold)): int(valid.sum())},
            }, ""

    def cleanup(self, name):
        from model_worker.runtime import RuntimeFailure

        self.cleanup_started.set()
        assert self.cleanup_release.wait(10), "测试未释放容器清理"
        if self.fail_cleanup:
            raise RuntimeFailure("CLEANUP_FAILED", "受控清理暂不可用")
        super().cleanup(name)


def consumer(env, runtime):
    from inference_worker.worker import InferenceWorker

    return InferenceWorker(
        env.sessions, env.store, runtime, env.root / "jobs", env.root / "results",
        binary_storage_root=env.binary_root,
    )
