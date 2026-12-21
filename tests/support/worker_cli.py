"""Controlled Docker and GPU command responses for fresh-process Worker tests."""

import json
import os
from pathlib import Path
from subprocess import CompletedProcess

import numpy as np
import rasterio

from tests.support.worker_fixtures import GPU_IMAGE


class ControlledDocker:
    def __init__(self, behavior):
        assert behavior in ("success", "interrupted")
        self.behavior = behavior
        self.containers = {}

    def __call__(self, arguments, *, timeout=30, check=True):
        command = arguments[1:3]
        if arguments[0] == "nvidia-smi":
            return CompletedProcess(arguments, 0, "GPU-fixture-0, 8.6, 580.1, 8192\n", "")
        if command == ["image", "inspect"]:
            assert arguments[3] == GPU_IMAGE
            return CompletedProcess(arguments, 0, json.dumps([{"Id": GPU_IMAGE}]), "")
        if command == ["container", "inspect"]:
            if arguments[3] not in self.containers:
                assert not check
                return CompletedProcess(arguments, 1, "", "No such container")
        elif command == ["create", "--name"]:
            mounts = {}
            for option in arguments:
                if option.startswith("type=bind,source="):
                    source, _, target = option.removeprefix("type=bind,source=").partition(",target=")
                    mounts[target.removesuffix(",readonly")] = Path(source)
            self.containers[arguments[3]] = mounts
        elif arguments[1] == "start":
            if self.behavior == "interrupted":
                os._exit(82)
            mounts = self.containers[arguments[2]]
            assert (mounts["/model"] / "weights/model.pth").read_bytes() == b'{"scale":2}'
            inputs = sorted(mounts["/input"].glob("*.tif"))
            valid_bands = []
            for source in inputs:
                with rasterio.open(source) as image:
                    valid_bands.append((image.read_masks() != 0).all(axis=0))
            with rasterio.open(inputs[0]) as first:
                profile = first.profile.copy()
            profile.update(count=1, dtype="uint8", nodata=255)
            with rasterio.open(mounts["/output"] / "mask.tif", "w", **profile) as target:
                target.write(np.where(np.logical_and.reduce(valid_bands), 1, 255).astype("uint8"), 1)
        elif arguments[1] == "inspect":
            assert arguments[2] in self.containers
            return CompletedProcess(arguments, 0, '[{"State":{"Running":false,"OOMKilled":false,"ExitCode":0}}]', "")
        elif command == ["rm", "--force"]:
            del self.containers[arguments[3]]
        else:
            assert command == ["logs", "--tail"], arguments
        return CompletedProcess(arguments, 0, "", "")
