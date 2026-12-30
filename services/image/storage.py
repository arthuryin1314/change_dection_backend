import re
from pathlib import Path
from uuid import UUID


UPLOAD_DIR = Path("uploads")
IMAGE_DIR = UPLOAD_DIR / "images"
_MAP_LAYER_PREFIX = "image_map_"


def map_layer_name(image_id: int, batch: UUID) -> str:
    return f"{_MAP_LAYER_PREFIX}{image_id}_{batch.hex}"


def map_layer_batch(layer: str) -> UUID | None:
    match = re.fullmatch(rf"{_MAP_LAYER_PREFIX}[0-9]+_([0-9a-f]{{32}})", layer)
    return UUID(hex=match[1]) if match else None
