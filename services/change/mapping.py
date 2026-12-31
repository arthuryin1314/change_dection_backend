from typing import cast

from models.change_results import ChangeResult, has_saved_matrix
from schemas.change.status import MappingStatus, SUCCEEDED
from services.change.artifacts import ARTIFACT_VERSION


def mapping_status(row: ChangeResult) -> MappingStatus:
    stored = getattr(row, "mapping_status", None)
    if stored is not None:
        return cast(MappingStatus, stored)
    if row.status != SUCCEEDED:
        return "NOT_STARTED"
    metadata = getattr(row, "artifact_metadata", None)
    if isinstance(metadata, dict) and metadata.get("artifact_version") == ARTIFACT_VERSION:
        return "SUCCEEDED"
    return "UNVERIFIED"


def matrix_ready(row: ChangeResult) -> bool:
    return has_saved_matrix(row) or (
        row.status == SUCCEEDED and row.matrix_m2 is not None and row.calculated_at is not None
    )
