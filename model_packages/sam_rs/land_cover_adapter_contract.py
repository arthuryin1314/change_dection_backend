"""Shared six-class probability helpers kept inside the isolated package."""

from __future__ import annotations

import numpy as np
import torch


CLASS_COUNT = 6
IMAGENET_MEAN = (0.485, 0.456, 0.406)
IMAGENET_STD = (0.229, 0.224, 0.225)


def normalize_imagenet(batch: np.ndarray) -> torch.Tensor:
    values = torch.from_numpy(np.asarray(batch, dtype=np.float32).copy())
    mean = torch.tensor(IMAGENET_MEAN, dtype=values.dtype).view(1, 3, 1, 1)
    std = torch.tensor(IMAGENET_STD, dtype=values.dtype).view(1, 3, 1, 1)
    return (values / 255.0 - mean) / std


def logits_to_probabilities(logits: torch.Tensor | tuple | list) -> np.ndarray:
    if isinstance(logits, (tuple, list)):
        logits = logits[0]
    if not isinstance(logits, torch.Tensor) or logits.ndim != 4 or logits.shape[1] != CLASS_COUNT:
        raise ValueError("模型输出必须为 N,6,H,W logits")
    return torch.softmax(logits, dim=1).detach().cpu().numpy().astype(np.float32, copy=False)
