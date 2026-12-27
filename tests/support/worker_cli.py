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
        self.states = {}

    def __call__(self, arguments, *, timeout=30, check=True):
        command = arguments[1:3]
        if arguments[0] == "nvidia-smi":
            return CompletedProcess(arguments, 0, "GPU-fixture-0, 8.6, 580.1, 8192\n", "")
        if command == ["info", "--format"]:
            return CompletedProcess(arguments, 0, "fixture-docker-engine", "")
        if command == ["image", "inspect"]:
            assert arguments[3] == GPU_IMAGE
            return CompletedProcess(arguments, 0, json.dumps([{"Id": GPU_IMAGE}]), "")
        if command == ["container", "inspect"]:
            name = arguments[3]
            if name not in self.containers:
                assert not check
                return CompletedProcess(arguments, 1, "", "No such container")
            result = {
                "Id": name.removeprefix("rs-infer-") * 2,
                "Name": "/" + name,
                "Image": GPU_IMAGE,
                "Config": {"Labels": {"rs.model-inference": "true"}},
                "HostConfig": {"DeviceRequests": [{"DeviceIDs": ["GPU-fixture-0"]}]},
                "Mounts": [
                    {"Source": str(source), "Destination": destination, "Type": "bind", "RW": destination == "/output"}
                    for destination, source in self.containers[name].items()
                ],
                "State": self.states[name],
            }
            return CompletedProcess(arguments, 0, json.dumps([result]), "")
        elif command == ["create", "--name"]:
            mounts = {}
            for option in arguments:
                if option.startswith("type=bind,source="):
                    source, _, target = option.removeprefix("type=bind,source=").partition(",target=")
                    mounts[target.removesuffix(",readonly")] = Path(source)
            self.containers[arguments[3]] = mounts
            self.states[arguments[3]] = {"Status": "created", "Running": False, "OOMKilled": False, "ExitCode": 0}
            return CompletedProcess(arguments, 0, arguments[3].removeprefix("rs-infer-") * 2, "")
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
            self.states[arguments[2]]["Status"] = "exited"
        elif arguments[1] == "inspect":
            assert arguments[2] in self.containers
            return CompletedProcess(arguments, 0, json.dumps([{"State": self.states[arguments[2]]}]), "")
        elif arguments[1] == "rm":
            target = arguments[-1]
            name = next(name for name in self.containers if target in (name, name.removeprefix("rs-infer-") * 2))
            del self.containers[name]
            del self.states[name]
        else:
            assert command == ["logs", "--tail"], arguments
        return CompletedProcess(arguments, 0, "", "")
