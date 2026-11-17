"""UNetFormer probability adapter; runner owns GeoTIFF IO and tiling."""

import json
from pathlib import Path

import numpy as np
import torch

from land_cover_adapter_contract import logits_to_probabilities, normalize_imagenet


class ModelAdapter:
    def __init__(self):
        self.model = None
        self.device = torch.device("cuda")

    def load(self):
        from geoseg.models.UNetFormer import UNetFormer

        config = json.loads(Path("config.json").read_text(encoding="utf-8"))
        self.model = UNetFormer(**config)
        checkpoint = torch.load("weights/unetformer.ckpt", map_location="cpu", weights_only=True)
        state = checkpoint.get("state_dict", checkpoint)
        state = {key.removeprefix("net."): value for key, value in state.items()}
        self.model.load_state_dict(state, strict=True)
        self.model.eval().to(self.device)

    def predict(self, batch: np.ndarray) -> np.ndarray:
        tensor = normalize_imagenet(batch).to(self.device)
        with torch.inference_mode():
            logits = self.model(tensor)
        return logits_to_probabilities(logits)
