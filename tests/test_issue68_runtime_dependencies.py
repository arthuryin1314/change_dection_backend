"""Regression seams for issue 68 package imports in the approved Torch image."""

import builtins
import importlib.util
from pathlib import Path
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.model_source


@pytest.fixture(autouse=True)
def clear_package_modules():
    prefixes = ("land_cover_adapter_contract", "emcad_compat_timm", "selfreg_compat_timm",
                "efficientvim_compat_timm", "efficientvim_compat_mm", "efficientViM",
                "efficientViM_utils", "lib", "network")
    for name in list(sys.modules):
        if name in prefixes or name.split(".", 1)[0] in prefixes:
            sys.modules.pop(name, None)
    yield
    for name in list(sys.modules):
        if name in prefixes or name.split(".", 1)[0] in prefixes:
            sys.modules.pop(name, None)


def _block_external_imports(monkeypatch, blocked):
    original_import = builtins.__import__
    for name in list(sys.modules):
        if name.split(".", 1)[0] in blocked:
            monkeypatch.delitem(sys.modules, name, raising=False)

    def importing(name, *args, **kwargs):
        if name.split(".", 1)[0] in blocked:
            raise ModuleNotFoundError(f"No module named '{name}'", name=name)
        return original_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", importing)


def _adapter_module(name, monkeypatch):
    pytest.importorskip("torch", reason="适配器依赖检查须在已有 Torch 的环境运行")
    folder = ROOT / "model_packages" / name
    spec = importlib.util.spec_from_file_location(f"issue68_{name}_adapter", folder / "adapter.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.syspath_prepend(str(ROOT / "model_packages"))
    monkeypatch.syspath_prepend(str(folder))
    spec.loader.exec_module(module)
    return module


def test_emcad_entrypoint_import_does_not_require_timm(monkeypatch):
    _block_external_imports(monkeypatch, {"timm"})
    _adapter_module("emcad", monkeypatch)


class ReachedWeightLoad(Exception):
    """Stop after model construction, at the expected checkpoint read."""


@pytest.mark.parametrize(("name", "blocked", "checkpoint"), [
    ("selfreg_unet", {"einops"}, "weights/selfreg_unet_best.pth"),
    ("efficientvim", {"timm", "mmcv", "mmseg"}, "weights/efficientvim_best.pth"),
])
def test_model_construction_reaches_checkpoint_without_external_imports(name, blocked, checkpoint, monkeypatch):
    _block_external_imports(monkeypatch, blocked)
    module = _adapter_module(name, monkeypatch)
    monkeypatch.chdir(ROOT / "model_packages" / name)
    monkeypatch.setattr(module.torch.cuda, "is_available", lambda: True)

    def stop_at_checkpoint(path, **kwargs):
        assert path == checkpoint
        assert kwargs == {"map_location": "cpu", "weights_only": False}
        raise ReachedWeightLoad

    monkeypatch.setattr(module.torch, "load", stop_at_checkpoint)
    with pytest.raises(ReachedWeightLoad):
        module.ModelAdapter().load()
