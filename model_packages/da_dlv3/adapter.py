"""DA-DLV3+ probability adapter; raster IO and tiling stay in rs_runner."""

import json
from pathlib import Path

import numpy as np
import torch

from land_cover_adapter_contract import logits_to_probabilities


class ModelAdapter:
    def __init__(self):
        self.model = None
        self.device = torch.device("cuda")

    def load(self):
        from nets.deeplabv3_plus import DeepLab

        torch.set_num_threads(2)
        config = json.loads(Path("config.json").read_text(encoding="utf-8"))
        self.model = DeepLab(**config, pretrained=False)
        state = torch.load("weights/best_epoch_weights.pth", map_location="cpu", weights_only=True)
        self.model.load_state_dict(state, strict=True)
        self.model.eval().to(self.device)

    def predict(self, batch: np.ndarray) -> np.ndarray:
        values = np.asarray(batch, dtype=np.float32)
        tensor = torch.from_numpy(values.copy()).to(self.device)
        with torch.inference_mode():
            logits = self.model(tensor)
        return logits_to_probabilities(logits)
