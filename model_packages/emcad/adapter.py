"""EMCAD adapter for the shared single-input land-cover runner."""

import json
from pathlib import Path
import sys

import numpy as np
import torch

from land_cover_adapter_contract import logits_to_probabilities


PACKAGE_ROOT = Path(__file__).resolve().parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from lib.networks import EMCADNet  # noqa: E402


class EMCADRuntimeError(RuntimeError):
    """A stable reason for a package that cannot run in the current Worker."""


class ModelAdapter:
    def __init__(self):
        self.model = None
        self.device = torch.device("cuda")

    def load(self):
        if not torch.cuda.is_available():
            raise EMCADRuntimeError("EMCAD 需要 CUDA GPU，当前运行环境暂不兼容")
        torch.set_num_threads(2)
        config = json.loads(Path("config.json").read_text(encoding="utf-8"))
        self.model = EMCADNet(
            num_classes=config["num_classes"],
            kernel_sizes=config["kernel_sizes"],
            expansion_factor=config["expansion_factor"],
            dw_parallel=config["dw_parallel"],
            add=config["add"],
            lgag_ks=config["lgag_ks"],
            activation=config["activation"],
            encoder=config["encoder"],
            pretrain=False,
        )
        checkpoint = torch.load("weights/emcad_best.pth", map_location="cpu", weights_only=False)
        state = checkpoint.get("model", checkpoint) if isinstance(checkpoint, dict) else checkpoint
        self.model.load_state_dict(state, strict=True)
        self.model.eval().to(self.device)

    def predict(self, batch: np.ndarray) -> np.ndarray:
        values = np.asarray(batch, dtype=np.float32)
        tensor = torch.from_numpy(values.copy()).to(self.device)
        with torch.inference_mode():
            logits = self.model(tensor)
        return logits_to_probabilities(logits)
