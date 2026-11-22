"""Minimal local hooks replacing the framework helpers used by EfficientViM."""

import logging
from pathlib import Path

import torch


class Registry:
    def __init__(self):
        self._items = {}

    def register_module(self, module=None):
        def register(value):
            self._items[value.__name__] = value
            return value

        return register(module) if module is not None else register

    def get(self, name):
        return self._items[name]


BACKBONES = Registry()


def get_root_logger():
    return logging.getLogger("efficientvim")


def load_checkpoint(path, **kwargs):
    return torch.load(Path(path), map_location=kwargs.get("map_location", "cpu"), weights_only=False)
