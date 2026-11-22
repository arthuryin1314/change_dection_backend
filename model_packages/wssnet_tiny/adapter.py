"""WSSNet_Tiny adapter for the shared single-input land-cover runner."""

import json
import importlib.util
from pathlib import Path
import sys

import numpy as np
import torch
import torch.nn.functional as F

from land_cover_adapter_contract import logits_to_probabilities


PACKAGE_ROOT = Path(__file__).resolve().parent
_models_spec = importlib.util.spec_from_file_location(
    "wssnet_tiny_models",
    PACKAGE_ROOT / "models" / "__init__.py",
    submodule_search_locations=[str(PACKAGE_ROOT / "models")],
)
_models_module = importlib.util.module_from_spec(_models_spec)
sys.modules[_models_spec.name] = _models_module
_models_spec.loader.exec_module(_models_module)
get_model = _models_module.get_model


class WSSNetRuntimeError(RuntimeError):
    """A stable reason for a package that cannot run in the current Worker."""


class ModelAdapter:
    def __init__(self):
        self.model = None
        self.device = torch.device("cuda")

    def load(self):
        if not torch.cuda.is_available():
            raise WSSNetRuntimeError("WSSNet_Tiny 需要 CUDA GPU，当前运行环境暂不兼容")
        torch.set_num_threads(2)
        config = json.loads(Path("config.json").read_text(encoding="utf-8"))
        self.model = get_model("WSSNet-Tiny", num_classes=config["num_classes"])
        checkpoint = torch.load("weights/wssnet_tiny_best.pth", map_location="cpu", weights_only=False)
        state = checkpoint.get("model", checkpoint) if isinstance(checkpoint, dict) else checkpoint
        self.model.load_state_dict(state, strict=True)
        self.model.eval().to(self.device)

    def predict(self, batch: np.ndarray) -> np.ndarray:
        values = np.asarray(batch, dtype=np.float32)
        tensor = torch.from_numpy(values.copy()).to(self.device)
        with torch.inference_mode():
            logits = self.model(tensor)
        if logits.shape[-2:] != tensor.shape[-2:]:
            logits = F.interpolate(logits, size=tensor.shape[-2:], mode="bilinear", align_corners=False)
        return logits_to_probabilities(logits)
