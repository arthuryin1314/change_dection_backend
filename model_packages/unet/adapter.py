"""U-Net probability adapter; raster IO and tiling stay in rs_runner."""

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
        from nets.unet import Unet

        config = json.loads(Path("config.json").read_text(encoding="utf-8"))
        self.model = Unet(pretrained=False, **config)
        state = torch.load("weights/best_epoch_weights.pth", map_location="cpu", weights_only=True)
        self.model.load_state_dict(state, strict=True)
        self.model.eval().to(self.device)

    def predict(self, batch: np.ndarray) -> np.ndarray:
        tensor = torch.from_numpy(np.asarray(batch, dtype=np.float32).copy()).to(self.device)
        with torch.inference_mode():
            logits = self.model(tensor)
        return logits_to_probabilities(logits)
