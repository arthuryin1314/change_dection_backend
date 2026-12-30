from dataclasses import dataclass
from datetime import datetime
import hashlib
import json
from typing import TypedDict

from sqlalchemy.ext.asyncio import AsyncSession

from services.image.errors import WorkflowError
from services.image.inputs import prepare_inputs
from services.image.snapshots import normalize_image_snapshot


class SourceReference(TypedDict):
    id: int
    name: str | None


class VersionedModelReference(SourceReference):
    version: str
    version_id: int


class ResultSourceSnapshot(TypedDict):
    image: SourceReference
    model: VersionedModelReference


def submitted_image_snapshot(image_id: int, metadata: dict) -> dict:
    fields = ("name", "capture_date", "satellite", "resolution", "resolution_x", "resolution_y")
    return normalize_image_snapshot({"id": image_id, **{key: metadata.get(key) for key in fields}})


def comparison_identity(before: str, after: str, contract: dict, before_image_id: int, after_image_id: int) -> str:
    payload = {
        **contract, "before_identity_sha256": before, "after_identity_sha256": after,
        "before_image_id": before_image_id, "after_image_id": after_image_id,
    }
    canonical = json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


async def comparison_input_unavailable(db: AsyncSession, user_id: int, submitted: dict) -> str | None:
    original = submitted.get("source_contents")
    if original is None:
        return None
    versions = submitted.get("content_versions", {})
    try:
        sources = await prepare_inputs(
            db, user_id, (submitted["before_image_id"], submitted["after_image_id"]), include_mask=True,
            expected_content_versions=(versions.get("before_image_content_version"), versions.get("after_image_content_version")),
        )
    except WorkflowError as exc:
        return str(exc)
    for period, source in zip(("before", "after"), sources, strict=True):
        if original[period] != {"sha256": source.sha256, "mask_sha256": source.mask_sha256}:
            return "原任务使用的影像或有效区域已更新，请重新选择影像。"
    return None


@dataclass(frozen=True)
class ResolvedPeriod:
    id: str
    identity_sha256: str
    source_image_id: int
    source_snapshot: ResultSourceSnapshot
    image_content_sha256: str
    inference_parameters: dict
    classification_scheme_version: str
    pipeline_version: str
    grid_policy_version: str
    completed_at: datetime
    classes_path: str
    valid_mask_path: str
    area_status: str
    class_area_m2: list | None
    area_completed_at: datetime | None
    area_failure_detail: str | None

    @classmethod
    def from_row(cls, row, source_snapshot: ResultSourceSnapshot):
        return cls(
            id=row.id,
            identity_sha256=row.identity_sha256,
            source_image_id=source_snapshot["image"]["id"],
            source_snapshot=source_snapshot,
            image_content_sha256=row.image_content_sha256,
            inference_parameters=dict(row.inference_parameters),
            classification_scheme_version=row.classification_scheme_version,
            pipeline_version=row.pipeline_version,
            grid_policy_version=row.grid_policy_version,
            completed_at=row.completed_at,
            classes_path=row.classes_path,
            valid_mask_path=row.valid_mask_path,
            area_status=row.area_status,
            class_area_m2=row.class_area_m2,
            area_completed_at=row.area_completed_at,
            area_failure_detail=row.area_failure_detail,
        )

    @property
    def snapshot(self) -> dict:
        return {
            "result_id": self.id,
            "identity_sha256": self.identity_sha256,
            "source_image_id": self.source_image_id,
            "source_model_id": self.source_snapshot["model"]["id"],
            "source": self.source_snapshot,
            "image_content_sha256": self.image_content_sha256,
            "inference_parameters": {
                key: value for key, value in self.inference_parameters.items() if key != "package_sha256"
            },
            "classification_scheme_version": self.classification_scheme_version,
            "pipeline_version": self.pipeline_version,
            "grid_policy_version": self.grid_policy_version,
            "completed_at": self.completed_at.isoformat(),
            "area_status": self.area_status,
            "class_area_m2": self.class_area_m2,
            "area_completed_at": (
                self.area_completed_at.isoformat()
                if self.area_completed_at is not None
                else None
            ),
            "area_failure_detail": self.area_failure_detail,
        }


@dataclass(frozen=True)
class ResolvedChangeInputs:
    before: ResolvedPeriod
    after: ResolvedPeriod

    @property
    def before_snapshot(self) -> dict:
        return self.before.snapshot

    @property
    def after_snapshot(self) -> dict:
        return self.after.snapshot
