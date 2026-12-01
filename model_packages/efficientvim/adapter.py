"""EfficientViM adapter for the shared single-input land-cover runner."""

from functools import partial
from pathlib import Path
import sys

import numpy as np
import torch
from torch import nn
from torch.nn import functional as F

from land_cover_adapter_contract import logits_to_probabilities


PACKAGE_ROOT = Path(__file__).resolve().parent
if str(PACKAGE_ROOT) not in sys.path:
    sys.path.insert(0, str(PACKAGE_ROOT))

class EfficientViMRuntimeError(RuntimeError):
    """A stable reason for a package that cannot run in the current Worker."""


class _ConvOnly(nn.Module):
    def __init__(self, in_channels, out_channels, kernel_size, padding=0):
        super().__init__()
        self.conv = nn.Conv2d(in_channels, out_channels, kernel_size, padding=padding)

    def forward(self, value):
        return self.conv(value)


class _ConvBatchNorm(nn.Module):
    def __init__(self, in_channels, out_channels):
        super().__init__()
        self.conv = nn.Conv2d(in_channels, out_channels, 3, padding=1, bias=False)
        self.bn = nn.BatchNorm2d(out_channels)
        self.activate = nn.ReLU(inplace=True)

    def forward(self, value):
        return self.activate(self.bn(self.conv(value)))


class _FPN(nn.Module):
    def __init__(self):
        super().__init__()
        self.lateral_convs = nn.ModuleList([
            _ConvOnly(224, 256, 1), _ConvOnly(320, 256, 1), _ConvOnly(512, 256, 1),
        ])
        self.fpn_convs = nn.ModuleList([_ConvOnly(256, 256, 3, padding=1) for _ in range(3)])

    def forward(self, features):
        laterals = [layer(feature) for layer, feature in zip(self.lateral_convs, features)]
        for index in range(len(laterals) - 1, 0, -1):
            laterals[index - 1] += F.interpolate(laterals[index], size=laterals[index - 1].shape[-2:], mode="nearest")
        outputs = [layer(value) for layer, value in zip(self.fpn_convs, laterals)]
        outputs.append(F.max_pool2d(outputs[-1], kernel_size=1, stride=2))
        return outputs


class _FPNHead(nn.Module):
    def __init__(self):
        super().__init__()
        # MMSeg FPNHead upsamples after each convolution above the finest level.
        upsample = partial(nn.Upsample, scale_factor=2, mode="bilinear", align_corners=False)
        self.scale_heads = nn.ModuleList([
            nn.Sequential(_ConvBatchNorm(256, 128)),
            nn.Sequential(_ConvBatchNorm(256, 128), upsample()),
            nn.Sequential(_ConvBatchNorm(256, 128), upsample(), _ConvBatchNorm(128, 128), upsample()),
            nn.Sequential(
                _ConvBatchNorm(256, 128), upsample(), _ConvBatchNorm(128, 128), upsample(),
                _ConvBatchNorm(128, 128), upsample(),
            ),
        ])
        self.conv_seg = nn.Conv2d(128, 6, 1)

    def forward(self, features):
        target_size = features[0].shape[-2:]
        merged = None
        for head, feature in zip(self.scale_heads, features):
            value = head(feature)
            if value.shape[-2:] != target_size:
                value = F.interpolate(value, size=target_size, mode="bilinear", align_corners=False)
            merged = value if merged is None else merged + value
        return self.conv_seg(merged)


class _EfficientSegmentor(nn.Module):
    def __init__(self, backbone):
        super().__init__()
        self.backbone = backbone
        self.neck = _FPN()
        self.decode_head = _FPNHead()

    def init_weights(self):
        pass

    def encode_decode(self, images, _metadata):
        return self.decode_head(self.neck(self.backbone(images)))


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
        from efficientViM import EfficientViM_M4
        torch.set_num_threads(2)
        self.model = _EfficientSegmentor(EfficientViM_M4(init_cfg=None))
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
        if logits.shape[-2:] != tensor.shape[-2:]:
            logits = F.interpolate(logits, size=tensor.shape[-2:], mode="bilinear", align_corners=False)
        return logits_to_probabilities(logits)
