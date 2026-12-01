"""Small timm compatibility surface used by the vendored Swin sources."""

from __future__ import annotations

import torch
from torch import nn


def to_2tuple(value):
    return value if isinstance(value, tuple) else (value, value)


def trunc_normal_(tensor, mean=0.0, std=1.0, a=-2.0, b=2.0):
    return nn.init.trunc_normal_(tensor, mean=mean, std=std, a=a, b=b)


class DropPath(nn.Module):
    def __init__(self, drop_prob=0.0):
        super().__init__()
        self.drop_prob = float(drop_prob)

    def forward(self, value):
        if self.drop_prob == 0.0 or not self.training:
            return value
        keep = 1.0 - self.drop_prob
        shape = (value.shape[0],) + (1,) * (value.ndim - 1)
        mask = value.new_empty(shape).bernoulli_(keep).div_(keep)
        return value * mask
