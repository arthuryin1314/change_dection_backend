"""SAM_RS adapter for the shared single-input land-cover runner."""

import json
from pathlib import Path
import sys

import numpy as np
import torch

from land_cover_adapter_contract import logits_to_probabilities


PACKAGE_ROOT = Path(__file__).resolve().parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from model.UNetFormer import UNetFormer  # noqa: E402


class SAMRSRuntimeError(RuntimeError):
    """A stable reason for a package that cannot run in the current Worker."""


class ModelAdapter:
    def __init__(self):
        self.model = None
        self.device = torch.device("cuda")

    def load(self):
        if not torch.cuda.is_available():
            raise SAMRSRuntimeError("SAM_RS 需要 CUDA GPU，当前运行环境暂不兼容")
        torch.set_num_threads(2)
        config = json.loads(Path("config.json").read_text(encoding="utf-8"))
        self.model = UNetFormer(**config)
        checkpoint = torch.load("weights/sam_rs_last.pth", map_location="cpu", weights_only=False)
        if not isinstance(checkpoint, dict) or "model" not in checkpoint:
            raise SAMRSRuntimeError("SAM_RS 权重不是包含 model 字段的受支持 checkpoint")
        self.model.load_state_dict(checkpoint["model"], strict=True)
        self.model.eval().to(self.device)

    def predict(self, batch: np.ndarray) -> np.ndarray:
        values = np.asarray(batch, dtype=np.float32)
        tensor = torch.from_numpy(values.copy()).to(self.device)
        with torch.inference_mode():
            logits = self.model(tensor)
        return logits_to_probabilities(logits)
