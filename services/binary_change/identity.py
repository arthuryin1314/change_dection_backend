"""Evidence that pins binary detection and repair to their original inputs."""

from hashlib import sha256
import json

from models.system_models import SystemModelVersion
from schemas.model.manifest import ModelManifest


_MODEL_FIELDS = ("id", "version_id", "version", "threshold", "package_sha256", "weight_sha256",
                 "code_config_sha256", "image_digest")


def binary_model_identity(version: SystemModelVersion, manifest: ModelManifest) -> dict:
    return {
        "id": version.model_id, "version_id": version.id, "version": manifest.version,
        "threshold": manifest.threshold, "package_sha256": version.package_sha256,
        "weight_sha256": version.weight_sha256, "code_config_sha256": version.code_config_sha256,
        "image_digest": version.image_digest,
    }


def has_original_binary_model_identity(saved: dict) -> bool:
    return all(saved.get(key) is not None for key in _MODEL_FIELDS)


def original_binary_model_matches(saved: dict, pinned: dict) -> bool:
    return has_original_binary_model_identity(saved) and all(saved[key] == pinned[key] for key in _MODEL_FIELDS)


def binary_result_identity(inputs: list[dict], model: dict) -> str:
    ordered_sources = [(source["id"], source["sha256"], source["mask_sha256"]) for source in inputs]
    values = [*ordered_sources, model["version_id"], model["threshold"]]
    return sha256(json.dumps(values, separators=(",", ":")).encode()).hexdigest()
