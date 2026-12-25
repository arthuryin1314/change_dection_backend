"""Register selected images against one account-scoped classification calculation."""

import asyncio
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

from rasterio.errors import RasterioError

from crud.identification import results as crud_results
from crud.inference import jobs as crud_jobs
from crud.model.catalog import get_system_model, get_version, lock_model_and_get_version
from schemas.identification.status import FAILED, PROCESSING, SUCCEEDED
from schemas.model.manifest import ModelManifest
from services.identification.artifacts import ArtifactCheck, artifact_paths, artifact_signatures, check_artifacts
from services.identification.errors import IdentificationBusyError, IdentificationConflictError
from services.identification.identity import ResultIdentity
from utils.gis.classification_area import summarize_classification_area_m2


def classification_identity(user_id, source_sha256, version) -> ResultIdentity:
    manifest = ModelManifest.model_validate(version.manifest)
    parameters = {"tile_size": manifest.tile_size, "overlap": manifest.overlap,
                  "model_version_id": version.id, "package_sha256": version.package_sha256}
    return ResultIdentity(user_id, source_sha256, version.weight_sha256, parameters, pipeline_version="rs-runner/v1")


def available_version(model, version) -> bool:
    return (model.model_type == "land-cover" and version is not None and version.model_id == model.id
            and version.status == "AVAILABLE" and version.image_digest is not None
            and version.package_sha256 is not None and version.manifest is not None)


async def get_model_version(db, model_id, *, version_id=None, lock=False):
    if lock:
        return await lock_model_and_get_version(db, model_id, version_id=version_id)
    model = await get_system_model(db, model_id)
    selected = version_id if version_id is not None else (model.production_version_id if model is not None else None)
    version = await get_version(db, selected) if selected is not None else None
    return model, version


def image_snapshot(image) -> dict:
    return {
        "id": image.id, "name": image.image_name,
        "capture_date": image.capture_date.isoformat() if image.capture_date is not None else None,
        "satellite": image.satellite,
        "resolution": format(Decimal(str(image.resolution)).quantize(Decimal("0.0001")), "f")
        if image.resolution is not None else None,
    }


@dataclass(frozen=True)
class InspectedArtifacts:
    check: ArtifactCheck
    areas: list[float] | None = None


@dataclass(frozen=True)
class ClassificationPreparation:
    version_id: int | None
    artifacts: dict[tuple[Path | None, Path | None], InspectedArtifacts]


async def prepare_classifications(db, user_id, model_id, sources, *, version_id=None) -> ClassificationPreparation:
    model, version = await get_model_version(db, model_id, version_id=version_id)
    selected_version_id = version.id if model is not None and available_version(model, version) else None
    candidates = {}
    if selected_version_id is not None:
        for digest in {source.sha256 for source in sources}:
            identity = classification_identity(user_id, digest, version)
            for row in await crud_results.records_for_computation(db, user_id, identity.sha256()):
                if row.status != SUCCEEDED:
                    continue
                key = artifact_paths(row)
                if key not in candidates or row.area_status != SUCCEEDED:
                    candidates[key] = SimpleNamespace(
                        classes_path=row.classes_path, valid_mask_path=row.valid_mask_path, crs=row.crs,
                        transform=row.transform, raster_width=row.raster_width, raster_height=row.raster_height,
                        needs_area=row.area_status != SUCCEEDED,
                    )
    await db.rollback()
    inspected = {paths: await asyncio.to_thread(_inspect, row) for paths, row in candidates.items()}
    return ClassificationPreparation(selected_version_id, inspected)


def _inspect(row) -> InspectedArtifacts:
    check = check_artifacts(row, verify_pixels=True)
    areas = None
    if check.status == "AVAILABLE" and row.needs_area:
        try:
            areas = summarize_classification_area_m2(row.classes_path, row.valid_mask_path)
        except (OSError, RasterioError, ValueError):
            # Area on this grid may be unsupported. A good raster remains reusable.
            pass
    return InspectedArtifacts(check, areas)


def _recheck(row, preparation: ClassificationPreparation) -> InspectedArtifacts:
    paths = artifact_paths(row)
    inspected = preparation.artifacts.get(paths)
    if inspected is None:
        # The worker checks every pixel before publishing a concurrent result.
        return InspectedArtifacts(check_artifacts(row))
    if inspected.check.status in ("AVAILABLE", "MISSING"):
        try:
            if artifact_signatures(paths) == inspected.check.contents:
                return inspected
        except OSError:
            pass
        return InspectedArtifacts(ArtifactCheck("UNREADABLE"))
    return inspected


async def stage_classification(db, image, model, version, user_id, source, preparation, *, repair_result_id=None):
    if version.id != preparation.version_id:
        raise IdentificationConflictError("模型版本已更新，请核对后重新提交", error_code="INPUT_VERSION_UNAVAILABLE")
    identity = classification_identity(user_id, source.sha256, version)
    candidates = await crud_results.records_for_computation(db, user_id, identity.sha256())
    selected = next((record for record in candidates if record.id == repair_result_id), None)
    if repair_result_id is not None and (selected is None or selected.status != SUCCEEDED or selected.source_image_id != image.id):
        raise IdentificationConflictError("原识别结果使用的影像或版本已更新，请核对资料")

    active = next((record for record in candidates if record.status == PROCESSING), None)
    waiting_job = await crud_jobs.get_classification_job(db, active.id, lock=True) if active is not None else None
    if waiting_job is not None and waiting_job.cleanup_pending:
        raise IdentificationBusyError("上次识别的临时文件尚未清理完，请稍后核对。")
    if waiting_job is not None and waiting_job.status not in ("QUEUED", "RUNNING"):
        candidates = await crud_results.records_for_computation(db, user_id, identity.sha256())
        waiting_job = None
    if waiting_job is not None:
        same_record = next((record for record in candidates if record.source_image_id == image.id
                            and (record.inference_job_id == waiting_job.id or record.id == waiting_job.result_id)), None)
        if same_record is not None:
            return same_record, waiting_job, "WAITING"

    reusable, repair_source, check = None, None, None
    if waiting_job is None:
        latest = candidates[0] if candidates else None
        if latest is not None and latest.status == FAILED:
            latest_job = await crud_jobs.get_classification_job(db, latest.id, lock=True)
            if latest_job is not None and latest_job.cleanup_pending:
                raise IdentificationBusyError("上次识别的临时文件尚未清理完，请稍后核对。")
        ordered = sorted(candidates, key=lambda record: (record.id != repair_result_id, record.source_image_id != image.id))
        for candidate in ordered:
            if candidate.status != SUCCEEDED:
                continue
            job = await crud_jobs.get_classification_job(db, candidate.id)
            if job is None or job.status != SUCCEEDED:
                continue
            inspected = _recheck(candidate, preparation)
            if inspected.check.status == "AVAILABLE":
                if inspected.areas is not None:
                    await crud_results.save_computation_areas(db, candidate, inspected.areas)
                if candidate.source_image_id == image.id:
                    return candidate, job, "REUSED"
                reusable = candidate, job
                break
            if inspected.check.status != "MISSING":
                raise IdentificationBusyError("分类成果暂时无法核实，请稍后核对，无需重新识别。",
                                              artifact_check=inspected.check.to_dict())
            if repair_source is None:
                repair_source, check = candidate, inspected.check

    now = datetime.now(timezone.utc)
    snapshot = {
        "image": image_snapshot(image),
        "model": {
            "id": model.id, "name": model.model_name, "version_id": version.id, "version": version.version,
            "image_digest": version.image_digest, "code_config_sha256": version.code_config_sha256,
            "weight_sha256": version.weight_sha256, "package_sha256": version.package_sha256,
        },
    }
    row = crud_results.add_result_record(
        db, result_id=uuid4().hex, user_id=user_id, image_id=image.id, source_snapshot=snapshot,
        identity_sha256=identity.sha256(), image_content_sha256=source.sha256, weight_content_sha256=version.weight_sha256,
        inference_parameters=dict(identity.inference_parameters), classification_scheme_version=identity.classification_scheme_version,
        pipeline_version=identity.pipeline_version, grid_policy_version=identity.grid_policy_version, now=now,
    )
    if waiting_job is not None:
        job, disposition = waiting_job, "WAITING"
    elif reusable is not None:
        reused_row, job = reusable
        crud_results.share_inference_output(row, reused_row)
        crud_results.complete_inference_result(row, now)
        disposition = "REUSED"
    else:
        await db.flush()
        job = crud_jobs.add_job(db, version.id, str(source.path), result_id=row.id)
        if repair_source is not None and check is not None:
            crud_results.stage_missing_artifact_repair(row, job, repair_source, check.missing)
        await db.flush()
        disposition = "CREATED"
    row.inference_job_id = job.id
    await db.flush()
    return row, job, disposition
