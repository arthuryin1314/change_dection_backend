import re
from pathlib import Path
from uuid import UUID


UPLOAD_DIR = Path("uploads")
IMAGE_DIR = UPLOAD_DIR / "images"


def map_layer_batch(layer: str) -> UUID | None:
    match = re.fullmatch(r"image_map_[0-9]+_([0-9a-f]{32})", layer)
    return UUID(hex=match[1]) if match else None
