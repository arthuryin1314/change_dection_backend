"""Shared six-class inference helpers for the isolated EfficientViM package."""

from __future__ import annotations

import numpy as np
import torch


CLASS_COUNT = 6


def logits_to_probabilities(logits: torch.Tensor | tuple | list) -> np.ndarray:
    if isinstance(logits, (tuple, list)):
        logits = logits[0]
    if not isinstance(logits, torch.Tensor) or logits.ndim != 4 or logits.shape[1] != CLASS_COUNT:
        raise ValueError("模型输出必须为 N,6,H,W logits")
    return torch.softmax(logits, dim=1).detach().cpu().numpy().astype(np.float32, copy=False)
