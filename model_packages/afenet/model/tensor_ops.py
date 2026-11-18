"""Small tensor reshape helpers used by the vendored AFENet model."""

import torch


def to_tokens(value: torch.Tensor) -> torch.Tensor:
    return value.flatten(2).transpose(1, 2)


def to_spatial(value: torch.Tensor, height: int, width: int) -> torch.Tensor:
    batch, _, channels = value.shape
    return value.transpose(1, 2).reshape(batch, channels, height, width)


def to_heads(value: torch.Tensor, heads: int) -> torch.Tensor:
    batch, channels, height, width = value.shape
    if channels % heads:
        raise ValueError("channel count must be divisible by attention heads")
    return value.reshape(batch, heads, channels // heads, height * width)


def from_heads(value: torch.Tensor, height: int, width: int) -> torch.Tensor:
    batch, heads, channels, _ = value.shape
    return value.reshape(batch, heads * channels, height, width)
