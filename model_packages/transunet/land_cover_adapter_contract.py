"""Shared six-class adapter helpers copied into each independent package at build time.

The Web process never imports this module.  It exists only as a source template
for the package builders and keeps the four adapters on the same numerical
contract while their model implementations remain independent.
"""

from __future__ import annotations

import numpy as np
import torch


CLASS_COUNT = 6
IMAGENET_MEAN = (0.485, 0.456, 0.406)
IMAGENET_STD = (0.229, 0.224, 0.225)


def normalize_imagenet(batch: np.ndarray) -> torch.Tensor:
    """Convert runner-provided RGB float32 blocks to UNetFormer input."""
    values = torch.from_numpy(np.asarray(batch, dtype=np.float32).copy())
    mean = values.new_tensor(IMAGENET_MEAN).view(1, 3, 1, 1)
    std = values.new_tensor(IMAGENET_STD).view(1, 3, 1, 1)
    return (values - mean) / std


def logits_to_probabilities(logits: torch.Tensor | tuple | list) -> np.ndarray:
    if isinstance(logits, (tuple, list)):
        logits = logits[0]
    if not isinstance(logits, torch.Tensor) or logits.ndim != 4 or logits.shape[1] != CLASS_COUNT:
        raise ValueError("模型输出必须为 N,6,H,W logits")
    return torch.softmax(logits, dim=1).detach().cpu().numpy().astype(np.float32, copy=False)
