"""Small timm compatibility surface used by the vendored EMCAD sources."""

from __future__ import annotations

import math

import torch
from torch import nn


def to_2tuple(value):
    return value if isinstance(value, tuple) else (value, value)


def trunc_normal_(tensor, mean=0.0, std=1.0, a=-2.0, b=2.0):
    return nn.init.trunc_normal_(tensor, mean=mean, std=std, a=a, b=b)


def trunc_normal_tf_(tensor, mean=0.0, std=1.0, a=-2.0, b=2.0):
    return trunc_normal_(tensor, mean=mean, std=std, a=a, b=b)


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


def named_apply(function, module, name='', depth_first=True, include_root=False):
    if depth_first:
        for child_name, child in module.named_children():
            named_apply(function, child, f'{name}.{child_name}' if name else child_name, True, True)
    if include_root:
        function(module, name)
    if not depth_first:
        for child_name, child in module.named_children():
            named_apply(function, child, f'{name}.{child_name}' if name else child_name, False, True)
    return module


def register_model(function):
    return function
