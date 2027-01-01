import asyncio
from collections import Counter
from collections.abc import Sequence
from typing import cast

from sqlalchemy.ext.asyncio import AsyncSession

from crud.binary_change.repairs import deletion_scope as binary_repair_scope
from crud.resource.cleanup import list_identification_artifacts
from models.binary_change_results import BinaryChangeResult
from models.change_results import ChangeResult
from models.classification_results import ClassificationResult
from schemas.change.status import ACTIVE_MAPPING_STATES
from schemas.history.contracts import HistoryDeletionImpact
from services.binary_change.repair_artifacts import deletion_raster_signatures
from services.change.artifacts import deletion_files as comparison_deletion_files
from services.change.mapping import mapping_attempt_id, mapping_status
from services.exports.history_deletion import deletion_impacts as export_impacts
from services.identification.storage import deletion_files as classification_deletion_files


HistoryResult = ClassificationResult | ChangeResult | BinaryChangeResult


async def collect_impacts(
    db: AsyncSession, user_id: int, candidates: Sequence[tuple[str | int, HistoryResult]], *,
    removed_identification_ids: set[str], lock: bool,
) -> tuple[list[HistoryDeletionImpact], list]:
    impacts: list[HistoryDeletionImpact] = []
    # Local identities are bound to confirmation but never exposed to callers.
    identities: list = []
    classification_ids = [row.id for _, row in candidates if isinstance(row, ClassificationResult)]
    comparison_ids = [row.id for _, row in candidates if isinstance(row, ChangeResult)]
    binary_ids = [row.id for _, row in candidates if isinstance(row, BinaryChangeResult)]

    for result_id, row in candidates:
        if isinstance(row, ChangeResult):
            status = mapping_status(row)
            if status in ACTIVE_MAPPING_STATES:
                operation = row.mapping_operation_id or mapping_attempt_id(row)
                impacts.append(dict(result_id=result_id, kind="change_mapping", action="stop",
                                    id=str(operation), status=status))
            for image_id in dict.fromkeys((row.before_image_id, row.after_image_id)):
                if image_id is not None:
                    impacts.append(dict(result_id=result_id, kind="original_image", action="keep", id=cast(int, image_id)))
            for source_id in dict.fromkeys((row.before_result_id, row.after_result_id)):
                if source_id is not None:
                    impacts.append(dict(result_id=result_id, kind="classification_source", action="keep", id=source_id))
        elif isinstance(row, ClassificationResult):
            if row.source_image_id is not None:
                impacts.append(dict(result_id=result_id, kind="original_image", action="keep", id=cast(int, row.source_image_id)))
        else:
            for source in row.inputs:
                impacts.append(dict(result_id=result_id, kind="original_image", action="keep",
                                    id=source["id"], name=source.get("name")))

    if classification_ids:
        retained = [item for item in await list_identification_artifacts(db, user_id)
                    if item[0] not in removed_identification_ids]
        artifacts = [(row.id, row.classes_path, row.valid_mask_path) for _, row in candidates
                     if isinstance(row, ClassificationResult)]
        for result_id, directory_id, snapshot in await asyncio.to_thread(classification_deletion_files, artifacts, retained):
            if snapshot is None:
                impacts.append(dict(result_id=result_id, kind="classification_source", action="keep", id=directory_id))
            else:
                impacts.append(dict(result_id=result_id, kind="result_artifact", action="delete", id=directory_id,
                                    name="识别栅格与有效区"))
                identities.append(snapshot)

    for result_id, filename, identity in await asyncio.to_thread(comparison_deletion_files, comparison_ids):
        impacts.append(dict(result_id=result_id, kind="result_artifact", action="delete", id=filename, name=filename))
        identities.append(identity)

    if binary_ids:
        for repair, job in await binary_repair_scope(db, user_id, binary_ids):
            impacts.append(dict(result_id=f"binary:{repair.result_id}", kind="binary_repair", action="stop",
                                id=repair.id, task_id=repair.personal_task_id, status=job.status,
                                created_at=job.created_at.isoformat()))
        rasters = await asyncio.to_thread(deletion_raster_signatures, binary_ids)
        for result_id, signature in zip(binary_ids, rasters, strict=True):
            if signature:
                impacts.append(dict(result_id=f"binary:{result_id}", kind="binary_raster", action="delete"))
                identities.append(signature)

    export_items, versions = await export_impacts(db, user_id, classification_ids, comparison_ids, binary_ids, lock=lock)
    impacts.extend(export_items)
    identities.extend(versions)
    return impacts, identities


def impact_counts(impacts: Sequence[HistoryDeletionImpact]) -> dict[str, int]:
    counts = Counter((item["kind"], item["action"]) for item in impacts)
    return {
        "binary_repairs_to_stop": counts[("binary_repair", "stop")],
        "binary_rasters_to_delete": counts[("binary_raster", "delete")],
        "pdf_reports_to_delete": counts[("pdf_report", "delete")],
        "pdf_reports_to_stop": counts[("pdf_report", "stop")],
        "change_zips_to_delete": counts[("change_zip", "delete")],
        "change_zips_to_stop": counts[("change_zip", "stop")],
    }
