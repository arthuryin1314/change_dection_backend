"""TransUNet probability adapter; runner owns GeoTIFF IO and tiling."""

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
        from networks.vit_seg_modeling import CONFIGS, VisionTransformer

        config = json.loads(Path("config.json").read_text(encoding="utf-8"))
        vit_config = CONFIGS[config["vit_name"]]
        vit_config.n_classes = config["num_classes"]
        vit_config.n_skip = config["n_skip"]
        self.model = VisionTransformer(vit_config, img_size=config["input_size"], num_classes=config["num_classes"])
        state = torch.load("weights/best_model.pth", map_location="cpu", weights_only=True)
        state = {key.removeprefix("module."): value for key, value in state.items()}
        self.model.load_state_dict(state, strict=True)
        self.model.eval().to(self.device)

    def predict(self, batch: np.ndarray) -> np.ndarray:
        tensor = torch.from_numpy(np.asarray(batch, dtype=np.float32).copy()).to(self.device)
        with torch.inference_mode():
            logits = self.model(tensor)
        return logits_to_probabilities(logits)
