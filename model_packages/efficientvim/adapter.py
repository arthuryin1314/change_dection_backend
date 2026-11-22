"""EfficientViM adapter for the shared single-input land-cover runner."""

from pathlib import Path
import sys

import numpy as np
import torch

from land_cover_adapter_contract import logits_to_probabilities


PACKAGE_ROOT = Path(__file__).resolve().parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

class EfficientViMRuntimeError(RuntimeError):
    """A stable reason for a package that cannot run in the current Worker."""


class ModelAdapter:
    def __init__(self):
        self.model = None
        self.device = torch.device("cuda")

    @staticmethod
    def _img_metas(images):
        batch, _, height, width = images.shape
        metadata = dict(
            ori_shape=(height, width, 3),
            img_shape=(height, width, 3),
            pad_shape=(height, width, 3),
            scale_factor=np.ones(4, dtype=np.float32),
            flip=False,
            flip_direction=None,
            img_norm_cfg=dict(
                mean=np.array([123.675, 116.28, 103.53], dtype=np.float32),
                std=np.array([58.395, 57.12, 57.375], dtype=np.float32),
                to_rgb=True,
            ),
        )
        return [metadata.copy() for _ in range(batch)]

    @staticmethod
    def _normalize(images):
        mean = images.new_tensor([123.675, 116.28, 103.53]).view(1, 3, 1, 1)
        std = images.new_tensor([58.395, 57.12, 57.375]).view(1, 3, 1, 1)
        return (images * 255.0 - mean) / std

    def load(self):
        if not torch.cuda.is_available():
            raise EfficientViMRuntimeError("EfficientViM 需要 CUDA GPU，当前运行环境暂不兼容")
        import efficientViM  # noqa: F401 - registers the native MMSeg backbone
        from mmcv import Config
        from mmseg.models import build_segmentor

        torch.set_num_threads(2)
        config = Config.fromfile(str(PACKAGE_ROOT / "configs/efficientvim.py"))
        config.model.backbone.init_cfg = None
        config.model.decode_head.num_classes = 6
        self.model = build_segmentor(
            config.model,
            train_cfg=config.get("train_cfg"),
            test_cfg=config.get("test_cfg"),
        )
        self.model.init_weights()
        checkpoint = torch.load("weights/efficientvim_best.pth", map_location="cpu", weights_only=False)
        state = checkpoint.get("state_dict", checkpoint) if isinstance(checkpoint, dict) else checkpoint
        self.model.load_state_dict(state, strict=True)
        self.model.eval().to(self.device)

    def predict(self, batch: np.ndarray) -> np.ndarray:
        values = np.asarray(batch, dtype=np.float32)
        tensor = torch.from_numpy(values.copy()).to(self.device)
        with torch.inference_mode():
            if hasattr(self.model, "encode_decode"):
                logits = self.model.encode_decode(self._normalize(tensor), self._img_metas(tensor))
            else:
                logits = self.model(tensor)
        return logits_to_probabilities(logits)
