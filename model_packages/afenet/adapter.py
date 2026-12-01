"""AFENet adapter; the runner owns GeoTIFF I/O, tiling and overlap fusion."""

import json
from pathlib import Path
import sys

import numpy as np
import torch

from land_cover_adapter_contract import logits_to_probabilities, normalize_imagenet


PACKAGE_ROOT = Path(__file__).resolve().parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

from model.AFENet import AFENet  # noqa: E402


class ModelAdapter:
    def __init__(self):
        self.model = None
        self.device = torch.device("cuda")

    def load(self):
        torch.set_num_threads(2)
        config = json.loads(Path("config.json").read_text(encoding="utf-8"))
        self.model = AFENet(num_classes=config["num_classes"], pretrained=False)
        checkpoint = torch.load("weights/best_epoch_weights.pth", map_location="cpu", weights_only=True)
        state = checkpoint.get("state_dict", checkpoint) if isinstance(checkpoint, dict) else checkpoint
        self.model.load_state_dict(state, strict=True)
        self.model.eval().to(self.device)

    def predict(self, batch: np.ndarray) -> np.ndarray:
        tensor = normalize_imagenet(batch).to(self.device)
        with torch.inference_mode():
            logits = self.model(tensor)
        return logits_to_probabilities(logits)
