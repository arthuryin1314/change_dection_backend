"""Regression seams for issue 68 package imports in the approved Torch image."""

import builtins
import importlib.util
from pathlib import Path
import sys

import pytest


ROOT = Path(__file__).resolve().parents[1]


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
    folder = ROOT / "model_packages" / name
    spec = importlib.util.spec_from_file_location(f"issue68_{name}_adapter", folder / "adapter.py")
    module = importlib.util.module_from_spec(spec)
    monkeypatch.syspath_prepend(str(ROOT / "model_packages"))
    monkeypatch.syspath_prepend(str(folder))
    spec.loader.exec_module(module)
    return module


def test_emcad_entrypoint_import_does_not_require_timm(monkeypatch):
    _block_external_imports(monkeypatch, {"timm"})

    try:
        _adapter_module("emcad", monkeypatch)
    except ModuleNotFoundError as error:
        pytest.fail(f"EMCAD adapter import still requires {error.name}")


def test_selfreg_load_does_not_require_einops(monkeypatch):
    _block_external_imports(monkeypatch, {"einops"})
    module = _adapter_module("selfreg_unet", monkeypatch)
    monkeypatch.setattr(module.torch.cuda, "is_available", lambda: True)

    try:
        module.ModelAdapter().load()
    except ModuleNotFoundError as error:
        pytest.fail(f"SelfReg-UNet load still requires {error.name}")
    except (FileNotFoundError, RuntimeError, OSError):
        pass


def test_efficientvim_load_does_not_require_external_framework_helpers(monkeypatch):
    _block_external_imports(monkeypatch, {"timm", "mmcv", "mmseg"})
    module = _adapter_module("efficientvim", monkeypatch)
    monkeypatch.setattr(module.torch.cuda, "is_available", lambda: True)

    try:
        module.ModelAdapter().load()
    except ModuleNotFoundError as error:
        pytest.fail(f"EfficientViM load still requires {error.name}")
    except (FileNotFoundError, RuntimeError, OSError):
        pass
