import hashlib
import json
from dataclasses import dataclass
from typing import Mapping

from utils.classification_contract import (
    CLASSIFICATION_SCHEME_VERSION,
    GRID_POLICY_VERSION,
    PIPELINE_VERSION,
)


PROCESSING = "PROCESSING"
SUCCEEDED = "SUCCEEDED"
FAILED = "FAILED"

@dataclass(frozen=True)
class ResultIdentity:
    user_id: int
    image_content_sha256: str
    weight_content_sha256: str
    inference_parameters: Mapping[str, object]
    classification_scheme_version: str = CLASSIFICATION_SCHEME_VERSION
    pipeline_version: str = PIPELINE_VERSION
    grid_policy_version: str = GRID_POLICY_VERSION

    def sha256(self) -> str:
        payload = {
            "classification_scheme_version": self.classification_scheme_version,
            "grid_policy_version": self.grid_policy_version,
            "image_content_sha256": self.image_content_sha256.lower(),
            "inference_parameters": self.inference_parameters,
            "pipeline_version": self.pipeline_version,
            "user_id": self.user_id,
            "weight_content_sha256": self.weight_content_sha256.lower(),
        }
        canonical = json.dumps(
            payload,
            ensure_ascii=False,
            sort_keys=True,
            separators=(",", ":"),
        )
        return hashlib.sha256(canonical.encode("utf-8")).hexdigest()
