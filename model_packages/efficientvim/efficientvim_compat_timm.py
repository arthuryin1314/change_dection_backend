"""Small timm compatibility surface used by the vendored EfficientViM source."""

from __future__ import annotations

import torch
from torch import nn


def trunc_normal_(tensor, mean=0.0, std=1.0, a=-2.0, b=2.0):
    return nn.init.trunc_normal_(tensor, mean=mean, std=std, a=a, b=b)


class SqueezeExcite(nn.Module):
    def __init__(self, channels, reduction=0.25):
        super().__init__()
        hidden = max(1, int(channels * reduction))
        self.fc1 = nn.Conv2d(channels, hidden, kernel_size=1)
        self.act = nn.ReLU(inplace=True)
        self.fc2 = nn.Conv2d(hidden, channels, kernel_size=1)
        self.gate = nn.Sigmoid()

    def forward(self, value):
        scale = value.mean((2, 3), keepdim=True)
        scale = self.gate(self.fc2(self.act(self.fc1(scale))))
        return value * scale
