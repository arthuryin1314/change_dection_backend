"""Boundary between the Web backend and the durable inference queue."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from services.inference.queue import QueuedInferenceRuntime


def get_inference_runtime() -> QueuedInferenceRuntime:
    from services.inference.queue import QUEUED_RUNTIME
    return QUEUED_RUNTIME
