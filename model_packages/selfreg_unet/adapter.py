"""SelfReg-UNet adapter for the shared single-input land-cover runner."""

import json
from pathlib import Path
import sys
from types import SimpleNamespace

import numpy as np
import torch

from land_cover_adapter_contract import logits_to_probabilities


PACKAGE_ROOT = Path(__file__).resolve().parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

class SelfRegUNetRuntimeError(RuntimeError):
    """A stable reason for a package that cannot run in the current Worker."""


class ModelAdapter:
    def __init__(self):
        self.model = None
        self.device = torch.device("cuda")

    def load(self):
        if not torch.cuda.is_available():
            raise SelfRegUNetRuntimeError("SelfReg-UNet 需要 CUDA GPU，当前运行环境暂不兼容")
        from network.vision_transformer import SwinUnet

        torch.set_num_threads(2)
        config = json.loads(Path("config.json").read_text(encoding="utf-8"))
        cfg = SimpleNamespace(
            DATA=SimpleNamespace(IMG_SIZE=config["input_size"]),
            MODEL=SimpleNamespace(
                NUM_CLASSES=config["num_classes"],
                DROP_RATE=0.0,
                DROP_PATH_RATE=config["drop_path_rate"],
                SWIN=SimpleNamespace(
                    PATCH_SIZE=4,
                    IN_CHANS=3,
                    EMBED_DIM=config["embed_dim"],
                    DEPTHS=config["depths"],
                    NUM_HEADS=config["num_heads"],
                    WINDOW_SIZE=config["window_size"],
                    MLP_RATIO=config["mlp_ratio"],
                    QKV_BIAS=True,
                    QK_SCALE=None,
                    APE=False,
                    PATCH_NORM=True,
                ),
            ),
            TRAIN=SimpleNamespace(USE_CHECKPOINT=False),
        )
        self.model = SwinUnet(cfg, img_size=config["input_size"], num_classes=config["num_classes"])
        checkpoint = torch.load("weights/selfreg_unet_best.pth", map_location="cpu", weights_only=False)
        state = checkpoint.get("model", checkpoint) if isinstance(checkpoint, dict) else checkpoint
        self.model.load_state_dict(state, strict=True)
        self.model.eval().to(self.device)

    def predict(self, batch: np.ndarray) -> np.ndarray:
        values = np.asarray(batch, dtype=np.float32)
        tensor = torch.from_numpy(values.copy()).to(self.device)
        with torch.inference_mode():
            logits = self.model(tensor)
        return logits_to_probabilities(logits)
