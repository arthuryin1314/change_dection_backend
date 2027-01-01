import asyncio
from collections.abc import Callable
from copy import deepcopy
from dataclasses import asdict
from pathlib import Path
from typing import TypeVar

import rasterio
from rasterio.errors import RasterioError

from crud.image import records as image_crud
from models.binary_change_results import BinaryAreaSummary, BinaryChangeResult
from schemas.change.contracts import REPORT_UNITS
from services.binary_change.artifacts import binary_artifact_path, binary_storage_root, render_binary_preview
from services.binary_change.errors import BinaryTaskError
from services.exports.pdf_sources import ReportCapture, ReportContext
from services.exports.sources import fingerprint
from services.image.report_sources import (
    image_report_metadata, read_original_thumbnail, report_original, report_resolution, verify_report_original,
)
from utils.content_hash import ContentChangedError, FileIdentity
from utils.report.pdf import build_binary_pdf
from utils.report.thumbnail_cache import ThumbnailCache


_PERIODS = ("before", "after")
_ThumbnailResult = TypeVar("_ThumbnailResult")


async def _report_inputs(db, user_id, result_id, *, lock_metadata=False):
    from services.binary_change.results import get_completed_task

    row, _ = await get_completed_task(db, user_id, result_id)
    if len(row.inputs) != 2:
        raise BinaryTaskError(409, "这条记录缺少两期原图的检测资料，无法生成报告",
                              missing_items=[{"resource": "original"}])
    images = {}
    for period, source in zip(_PERIODS, row.inputs, strict=True):
        image_id = source.get("id")
        images[period] = await image_crud.get_image_by_id(db, image_id, user_id, lock=lock_metadata) if image_id is not None else None
    return row, images


def _context(row, images):
    metadata = {period: image_report_metadata(image) for period, image in images.items()}
    names = [metadata[period]["name"] for period in _PERIODS]
    return ReportContext(
        fingerprint(row.identity_sha256, row.succeeded_at.isoformat(),
                    row.artifact.get("sha256") if row.artifact is not None else None),
        " → ".join(name for name in names if name) if all(names) else None,
        metadata,
    )


async def report_context(db, user_id: int, result_id: str, *, lock_metadata: bool = False) -> ReportContext:
    row, images = await _report_inputs(db, user_id, result_id, lock_metadata=lock_metadata)
    return _context(row, images)


async def capture_report(db, user_id: int, result_id: str, unit: str, *, snapshot: dict | None = None) -> ReportCapture:
    row, images = await _report_inputs(db, user_id, result_id)
    if unit not in REPORT_UNITS:
        raise BinaryTaskError(422, "请选择平方米、公顷或平方千米作为面积单位", error_code="INVALID_FIELD", field="unit")
    context = _context(row, images)
    if snapshot is not None and snapshot["source_key"] != context.source_key:
        raise BinaryTaskError(409, "原报告对应的成果版本已变化，请刷新后查看当前成果。", error_code="REPORT_SOURCE_CHANGED")
    originals = {}
    missing = []
    for period, source in zip(_PERIODS, row.inputs, strict=True):
        if not source.get("path") or not source.get("sha256"):
            missing.append(period)
        else:
            originals[period] = report_original(
                images[period], source["path"], source["sha256"], source.get("mask_sha256"), image_id=source.get("id"),
            )
    _raise_missing_originals(missing)
    if snapshot is not None:
        return ReportCapture(deepcopy(snapshot), context.source_key, context.source_name)
    frozen = {
        "version": 1, "source_key": context.source_key, "result_id": row.id, "unit": unit,
        "metadata": context.metadata,
        "originals": originals, "model": row.model, "artifact": row.artifact,
    }
    return ReportCapture(frozen, context.source_key, context.source_name)


def _raise_missing_originals(missing):
    if missing:
        labels = "、".join("前期" if period == "before" else "后期" for period in missing)
        raise BinaryTaskError(
            409, f"{labels}原图缺失、已变更或不可读取，无法生成报告",
            missing_items=[{"period": period, "resource": "original"} for period in missing],
        )


def _raster_details(snapshot: dict) -> tuple[Path, BinaryAreaSummary]:
    from services.binary_change.results import _raster_error, inspect_saved_raster

    result_id, artifact = snapshot["result_id"], snapshot["artifact"]
    try:
        path = binary_artifact_path(binary_storage_root(), result_id)
    except OSError as exc:
        raise _raster_error("temporarily_unreadable") from exc
    areas = artifact.get("areas") if artifact is not None else None
    verified = snapshot.get("verified_raster")
    try:
        identity = asdict(FileIdentity.from_path(path, follow_symlinks=False))
    except OSError:
        identity = None
    if verified is not None and identity == verified["identity"]:
        return path, verified["areas"]
    inspected = inspect_saved_raster(result_id, artifact, read_areas=areas is None)
    if inspected.path is None:
        raise _raster_error(inspected.status)
    if areas is None:
        assert inspected.calculated_areas is not None
        areas = inspected.calculated_areas
    try:
        current_identity = asdict(FileIdentity.from_path(path, follow_symlinks=False))
    except OSError as exc:
        raise _raster_error("temporarily_unreadable") from exc
    if identity != current_identity:
        raise _raster_error("temporarily_unreadable")
    snapshot["verified_raster"] = {"identity": identity, "areas": areas}
    return path, areas


def _check_paths(snapshot):
    from services.binary_change.results import _raster_error, _read_failure_status

    if snapshot["artifact"] is None:
        raise _raster_error("pending_verification")
    try:
        path = binary_artifact_path(binary_storage_root(), snapshot["result_id"])
        FileIdentity.from_path(path, follow_symlinks=False)
    except FileNotFoundError as exc:
        status = _read_failure_status(snapshot["result_id"], snapshot["artifact"])
        raise _raster_error(status) from exc
    except OSError as exc:
        raise _raster_error("temporarily_unreadable") from exc
    missing = []
    for period in _PERIODS:
        try:
            FileIdentity.from_path(Path(snapshot["originals"][period]["path"]))
        except OSError:
            missing.append(period)
    _raise_missing_originals(missing)


async def prepare_report(db, user_id: int, result_id: str, unit: str) -> None:
    captured = await capture_report(db, user_id, result_id, unit)
    await asyncio.to_thread(_check_paths, captured.snapshot)


def verify_captured_report(snapshot: dict) -> None:
    _raster_details(snapshot)
    missing = []
    for period in _PERIODS:
        source = snapshot["originals"][period]
        try:
            path, _, _ = verify_report_original(source)
            with rasterio.open(path) as dataset:
                if dataset.count == 0:
                    raise ValueError("原始影像没有可读波段")
        except (OSError, RasterioError, ValueError):
            missing.append(period)
    _raise_missing_originals(missing)


def _use_binary_thumbnail(
    snapshot: dict, path: Path, use: Callable[[str, Callable[[], bytes]], _ThumbnailResult],
) -> _ThumbnailResult:
    key = fingerprint("report-binary-png-gray207-v1", snapshot["artifact"]["sha256"])

    def check_unchanged():
        if asdict(FileIdentity.from_path(path, follow_symlinks=False)) != snapshot["verified_raster"]["identity"]:
            raise ContentChangedError()

    def build():
        change_png = render_binary_preview(path, nodata_gray=207)
        check_unchanged()
        return change_png

    thumbnail = use(key, build)
    check_unchanged()
    return thumbnail


def prepare_binary_thumbnail(result: BinaryChangeResult, cache: ThumbnailCache) -> str | None:
    if result.succeeded_at is None or result.artifact is None:
        return None
    snapshot = {"result_id": result.id, "artifact": result.artifact}
    path, _ = _raster_details(snapshot)
    return _use_binary_thumbnail(snapshot, path, lambda key, build: key if cache.prepare("binary", result.id, key, build) else None)


def render_captured_report(
    snapshot: dict, progress: Callable[[int, str], None], *, thumbnail_dir: Path | None = None,
    thumbnail_cache: ThumbnailCache | None = None,
) -> bytes:
    from services.binary_change.results import _raster_error, _read_failure_status

    progress(20, "VERIFYING_SOURCES")
    path, areas = _raster_details(snapshot)
    progress(45, "PREPARING_IMAGES")
    periods = []
    missing = []
    for period in _PERIODS:
        source = snapshot["originals"][period]
        try:
            photo, _, _, _ = read_original_thumbnail(
                source, thumbnail_dir, allow_grayscale=True, thumbnail_cache=thumbnail_cache,
            )
        except (OSError, RasterioError, ValueError):
            missing.append(period)
        else:
            metadata = snapshot["metadata"][period]
            periods.append(({**metadata, "resolution": report_resolution(metadata)}, photo))
    _raise_missing_originals(missing)
    try:
        def use(key, build):
            if thumbnail_cache is not None:
                return thumbnail_cache.render("binary", snapshot["result_id"], key, build)
            return build()

        change_png = _use_binary_thumbnail(snapshot, path, use)
    except (OSError, RasterioError) as exc:
        raise _raster_error(_read_failure_status(snapshot["result_id"], snapshot["artifact"])) from exc
    progress(80, "RENDERING_PDF")
    return build_binary_pdf(snapshot["result_id"], snapshot["model"], periods, change_png, areas, unit=snapshot["unit"])
