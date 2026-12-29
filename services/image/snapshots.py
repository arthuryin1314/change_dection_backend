"""Serialize image metadata saved with identification and comparison results."""

from models.images import Image
from schemas.image.resolution import read_resolution


def normalize_image_snapshot(snapshot: dict) -> dict:
    horizontal, vertical = read_resolution(
        snapshot.get("resolution"), snapshot.get("resolution_x"), snapshot.get("resolution_y"),
    )
    return {
        **snapshot,
        "resolution": format(horizontal, ".4f") if horizontal is not None and horizontal == vertical else None,
        "resolution_x": format(horizontal, ".4f") if horizontal is not None else None,
        "resolution_y": format(vertical, ".4f") if vertical is not None else None,
    }


def image_snapshot(image: Image) -> dict:
    return normalize_image_snapshot({
        "id": image.id,
        "name": image.image_name,
        "capture_date": image.capture_date.isoformat() if image.capture_date is not None else None,
        "satellite": image.satellite,
        "resolution": image.resolution,
        "resolution_x": image.resolution_x,
        "resolution_y": image.resolution_y,
    })
