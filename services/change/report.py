import asyncio
import io
from collections.abc import Callable, Iterable
from copy import deepcopy
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import TypeVar, cast
from uuid import UUID

import rasterio
from PIL import Image
from rasterio.errors import RasterioError

from crud.change import results as change_crud
from crud.identification import results as classification_crud
from crud.image import records as image_crud
from models.classification_results import ClassificationResult
from schemas.change.contracts import REPORT_UNITS
from schemas.change.status import SUCCEEDED
from schemas.exports.pdf import ReportUnit
from services.change.artifact_access import (
    check_mapping_access, needs_legacy_artifact_verification, readable_artifact_path, verify_legacy_artifact_metadata,
)
from services.change.artifacts import (
    ARTIFACT_FILES, MAX_VISUAL_EDGE, VERIFICATION_VERSION, read_artifact_legend, resolve_saved_artifact,
    vector_source_artifact_metadata,
)
from services.change.errors import ChangeResultError
from services.change.mapping import mapping_status
from services.exports import legacy_pdf
from services.exports.pdf_sources import ReportCapture, ReportContext
from services.exports.sources import fingerprint
from services.image.report_sources import (
    image_report_metadata, read_original_thumbnail, report_original, report_resolution, verify_report_original,
)
from services.resource.heavy_tasks import heavy_tasks
from utils.content_hash import ContentChangedError, FileIdentity, resolve_stable_content_sha256
from utils.gis.classification_area import validate_class_area_m2
from utils.gis.classification_result_lock import classification_raster_read_lock
from utils.gis.classification_storage import saved_raster_grid
from utils.report.images import check_report_classification_grid, read_report_classification
from utils.report.pdf import build_pdf, format_crs_label, format_report_datetime
from utils.report.thumbnail_cache import ThumbnailCache, read_thumbnail, save_thumbnail


_PERIODS = ("before", "after")
_ThumbnailResult = TypeVar("_ThumbnailResult")
_PeriodReport = tuple[dict | None, dict[str, str] | None]
_PeriodMapper = Callable[[Callable[[str], _PeriodReport], tuple[str, str]], Iterable[_PeriodReport]]
_PERIOD_LABELS = {"before": "前期", "after": "后期"}
_REPORT_RESOURCE_LABELS = {
    "classification": "分类结果", "image": "原图内容版本", "original": "原始影像",
    "mask": "分类图及有效掩膜", "area": "分类面积统计",
}
_UNREADABLE_MAPPING = "变化图暂时无法读取，报告尚未生成。请稍后核对结果。"
_MISSING_MAPPING = "请先重新生成变化转移图，再生成完整报告。"
_TRANSITION_LABELS = {"transition_geotiff": "转移栅格", "visualization_png": "转移预览图", "legend": "转移图例"}


class ReportError(Exception):
    def __init__(self, http_status, message, missing_items=None, **data):
        super().__init__(message)
        self.status = http_status
        self.message = message
        self.data = {"missing_items": missing_items or [], **data}
        if missing_items:
            self.data.setdefault("error_code", "REPORT_ITEMS_MISSING")
            self.data.setdefault("status", SUCCEEDED)
            self.data.setdefault("actions", ["check_result"])


def _valid_area(values):
    try:
        validate_class_area_m2(values)
    except (ValueError, TypeError):
        return False
    return True


def _resolve_area(snapshot, classification):
    snapshot_area = snapshot.get("class_area_m2")
    if _valid_area(snapshot_area):
        return snapshot_area
    classification_area = classification.class_area_m2
    return classification_area if _valid_area(classification_area) else None


def _report_path_error(exc, *, kind=None):
    label = _TRANSITION_LABELS.get(kind)
    item = {"resource": "transition_artifact"}
    details = {"artifact": kind} if label else {}
    if isinstance(exc, ChangeResultError) and (exc.data or {}).get("artifact_status") != "UNREADABLE":
        message = f"缺少{label}。{_MISSING_MAPPING}" if label else _MISSING_MAPPING
        return ReportError(409, message, [item], error_code="CHANGE_MAPPING_MISSING", **details)
    message = f"暂时无法读取{label}。{_UNREADABLE_MAPPING}" if label else _UNREADABLE_MAPPING
    return ReportError(409, message, [item], error_code="CHANGE_MAPPING_UNREADABLE", **details)


def _mapping_access(row):
    try:
        return check_mapping_access(row, "report")
    except ChangeResultError as exc:
        data = exc.data or {}
        message = _MISSING_MAPPING if data.get("error_code") == "CHANGE_MAPPING_REQUIRED" else str(exc)
        if data.get("error_code") == "CHANGE_MAPPING_REQUIRED":
            data = {**data, "missing_items": [{"resource": "transition_artifact"}]}
        raise ReportError(exc.status, message, **data) from exc


async def _owned_history(db, user_id, result_id):
    row = await change_crud.get_history_by_id(db, int(result_id), user_id)
    if row is None:
        raise ReportError(404, "历史记录不存在或无权访问", error_code="NOT_FOUND")
    return row


async def _report_history(db, user_id, result_id, unit):
    row = await _owned_history(db, user_id, result_id)
    if row.matrix_m2 is None or row.calculated_at is None:
        raise ReportError(409, "历史结果数据不完整，无法生成报告。请联系开发人员", error_code="RESULT_INCOMPLETE", status="INCOMPLETE")
    if unit not in REPORT_UNITS:
        raise ReportError(422, "请选择平方米、公顷或平方千米作为面积单位", error_code="INVALID_FIELD", field="unit")
    return row


def _period_snapshot(row, period):
    return getattr(row, f"{period}_snapshot") or {}


def _report_image_id(saved):
    image_reference = (saved.get("source") or {}).get("image") or {}
    return saved.get("source_image_id") or image_reference.get("id")


async def _read_images(db, user_id, row, *, lock_metadata=False):
    images = {}
    for period in _PERIODS:
        image_id = _report_image_id(_period_snapshot(row, period))
        images[period] = await image_crud.get_image_by_id(db, image_id, user_id, lock=lock_metadata) if image_id is not None else None
    return images


def _context(row, images):
    metadata = {period: image_report_metadata(image) for period, image in images.items()}
    names = [metadata[period]["name"] for period in _PERIODS]
    source_key = fingerprint(
        getattr(row, "analysis_identity_sha256", None),
        row.calculated_at.isoformat() if row.calculated_at is not None else None,
        tuple(_period_snapshot(row, period).get("identity_sha256") for period in _PERIODS),
        mapping_status(row) == "LEGACY_NO_MAP",
        vector_source_artifact_metadata(row.artifact_metadata),
    )
    return ReportContext(source_key, " → ".join(name for name in names if name) if all(names) else None, metadata)


async def report_context(db, user_id: int, result_id: str, *, lock_metadata: bool = False) -> ReportContext:
    row = await _owned_history(db, user_id, result_id)
    return _context(row, await _read_images(db, user_id, row, lock_metadata=lock_metadata))


def _grid_data(row):
    return {
        "crs": row.crs, "transform": row.transform,
        "raster_width": row.raster_width, "raster_height": row.raster_height,
    }


async def _period_sources(db, row, user_id, images):
    periods = {}
    missing = []
    for period in _PERIODS:
        saved = _period_snapshot(row, period)
        result_id = saved.get("result_id")
        record = await classification_crud.get_result_by_id(db, result_id, user_id) if result_id else None
        image = images[period]
        resource = None
        if record is None or record.status != SUCCEEDED or (
            saved.get("identity_sha256") is not None and saved["identity_sha256"] != record.identity_sha256
        ):
            resource = "classification"
        elif saved.get("image_content_sha256") not in (None, record.image_content_sha256):
            resource = "image"
        elif image is None or image.img_path is None or record.image_content_sha256 is None:
            resource = "original"
        elif not record.classes_path or not record.valid_mask_path:
            resource = "mask"
        elif (area := _resolve_area(saved, record)) is None:
            resource = "area"
        if resource is not None:
            missing.append({"period": period, "resource": resource})
            continue
        inference_parameters = saved.get("inference_parameters") or getattr(record, "inference_parameters", None) or {}
        periods[period] = {
            "original": report_original(image, image.img_path, record.image_content_sha256,
                                        inference_parameters.get("mask_sha256"), image_id=_report_image_id(saved)),
            "classification_id": result_id,
            "classes_path": record.classes_path, "valid_mask_path": record.valid_mask_path,
            "grid": _grid_data(record), "area": area,
            "model": (saved.get("source") or {}).get("model") or {},
            "inference_parameters": inference_parameters,
        }
    _raise_missing(missing)
    signatures = (getattr(row, "analysis_metadata", None) or {}).get("source_file_signatures")
    if signatures is not None:
        for offset, period in enumerate(_PERIODS):
            periods[period]["classification_identities"] = signatures[offset * 2:offset * 2 + 2]
    return periods


def _raise_missing(missing):
    if missing:
        labels = "、".join(f"{_PERIOD_LABELS[item['period']]}{_REPORT_RESOURCE_LABELS[item['resource']]}" for item in missing)
        raise ReportError(409, f"无法生成报告，请核对{labels}。", missing)


async def _capture(db, user_id, result_id, unit, snapshot, *, verify_legacy):
    row = await _report_history(db, user_id, result_id, unit)
    mapping = _mapping_access(row)
    if verify_legacy and mapping != "LEGACY_NO_MAP" and needs_legacy_artifact_verification(row):
        try:
            await verify_legacy_artifact_metadata(db, row)
        except ChangeResultError as exc:
            raise ReportError(exc.status, str(exc), **(exc.data or {})) from exc
        row = await _owned_history(db, user_id, result_id)
        mapping = _mapping_access(row)
        if mapping == "UNVERIFIED":
            # The verifier established provenance for a history without a persisted mapping status.
            if (row.artifact_metadata or {}).get("verification_version") != VERIFICATION_VERSION:
                raise ReportError(409, "暂时无法确认这条历史的变化图来源，核实后才能生成报告。",
                                  error_code="CHANGE_MAPPING_UNVERIFIED")
    images = await _read_images(db, user_id, row)
    context = _context(row, images)
    if snapshot is not None and snapshot["source_key"] != context.source_key:
        raise ReportError(409, "原报告对应的成果版本已变化，请刷新后查看当前成果。", error_code="REPORT_SOURCE_CHANGED")
    periods = await _period_sources(db, row, user_id, images)
    if snapshot is not None:
        # The owned sources must still exist. Rendering uses the frozen evidence from the selected report.
        return ReportCapture(deepcopy(snapshot), context.source_key, context.source_name)
    captured = {
        "version": 1, "source_key": context.source_key, "result_id": row.id, "unit": unit,
        "metadata": context.metadata,
        "periods": periods, "detection_time": format_report_datetime(row.calculated_at),
        "matrix_m2": row.matrix_m2, "common_valid_area_m2": row.common_valid_area_m2,
        "analysis_identity_sha256": getattr(row, "analysis_identity_sha256", None),
        "calculation_version": getattr(row, "calculation_version", None),
        "grid_policy_version": getattr(row, "grid_policy_version", None),
        "transition": None if mapping == "LEGACY_NO_MAP" else {
            "grid": _grid_data(row), "metadata": row.artifact_metadata, "statistics": row.transition_snapshot,
        },
    }
    return ReportCapture(captured, context.source_key, context.source_name)


async def capture_report(db, user_id: int, result_id: str, unit: str, *, snapshot: dict | None = None) -> ReportCapture:
    """Freeze the catalog values and detection evidence needed to generate one PDF."""
    return await _capture(db, user_id, result_id, unit, snapshot, verify_legacy=True)


def _transition_paths(snapshot: dict) -> dict[str, Path]:
    transition = snapshot["transition"]
    if not isinstance(transition["statistics"], dict):
        raise ReportError(409, f"缺少转移统计资料。{_MISSING_MAPPING}", [{"resource": "transition_artifact"}],
                          error_code="CHANGE_MAPPING_MISSING")
    paths = {}
    for kind in ARTIFACT_FILES:
        try:
            paths[kind] = resolve_saved_artifact(snapshot["result_id"], transition["metadata"], kind)
        except (OSError, ChangeResultError) as exc:
            raise _report_path_error(exc, kind=kind) from exc
    return paths


def _check_paths(snapshot):
    if snapshot["transition"] is not None:
        _transition_paths(snapshot)
    missing = []
    for period, source in snapshot["periods"].items():
        try:
            FileIdentity.from_path(Path(source["original"]["path"]))
        except OSError:
            missing.append({"period": period, "resource": "original"})
            continue
        try:
            _classification_identity(source)
        except OSError:
            missing.append({"period": period, "resource": "mask"})
    _raise_missing(missing)


async def prepare_report(db, user_id: int, result_id: str, unit: str) -> None:
    captured = await _capture(db, user_id, result_id, unit, None, verify_legacy=False)
    await asyncio.to_thread(_check_paths, captured.snapshot)


def _verify_transition(snapshot):
    transition = snapshot["transition"]
    paths = _transition_paths(snapshot)
    kind = None
    try:
        identities = {kind: asdict(FileIdentity.from_path(path)) for kind, path in paths.items()}
        if identities == transition.get("verified_identities"):
            return paths
        grid = saved_raster_grid(SimpleNamespace(**transition["grid"]))
        metadata = dict(transition["metadata"])
        checked_digests = dict(transition.get("checked_digests", {}))
        # Mapping publication already validated every pixel against the original sources.
        # A full digest match pins these bytes to that validation without decoding every block again.
        source_version = metadata.get("source_version")
        analysis_identity = snapshot.get("analysis_identity_sha256")
        mapping_verified = (metadata.get("verification_version") == VERIFICATION_VERSION
                            and analysis_identity is not None and isinstance(source_version, dict)
                            and source_version.get("analysis_identity_sha256") == analysis_identity
                            and bool(metadata["transition_geotiff"].get("sha256")))
        for kind, path in paths.items():
            if kind in checked_digests:
                metadata[kind] = {**metadata[kind], "sha256": checked_digests[kind]}
            readable_artifact_path(
                snapshot["result_id"], metadata, kind, grid, verify_all=True, scan_transition_pixels=not mapping_verified,
            )
            if metadata[kind].get("sha256") is None:
                checked_digests[kind], _ = resolve_stable_content_sha256(path)
            if identities[kind] != asdict(FileIdentity.from_path(path)):
                raise ContentChangedError()
        transition["verified_identities"] = identities
        transition["checked_digests"] = checked_digests
        return paths
    except (OSError, ChangeResultError) as exc:
        raise _report_path_error(exc, kind=kind) from exc


def _classification_busy():
    return ReportError(
        409, "分类图暂时打不开，报告尚未生成。请稍后点“重试”。",
        error_code="RESOURCE_BUSY", status=SUCCEEDED, retryable=True, auto_retry=False, actions=["retry"],
    )


def _classification_identity(source):
    return [asdict(FileIdentity.from_path(Path(source[key]))) for key in ("classes_path", "valid_mask_path")]


def _classification_grid(source, expected_identities):
    identities = _classification_identity(source)
    if expected_identities is not None and expected_identities != identities:
        raise ContentChangedError()
    return saved_raster_grid(SimpleNamespace(**source["grid"])), identities


def _use_classification_thumbnail(
    source, use: Callable[[str, Callable[[], bytes]], _ThumbnailResult],
) -> _ThumbnailResult:
    with classification_raster_read_lock(source["classes_path"], source["valid_mask_path"]):
        grid, identities = _classification_grid(source, source.get("classification_identities"))
        key = fingerprint("report-classification-png-v1", identities, source["grid"])

        def check_unchanged():
            if _classification_identity(source) != identities:
                raise ContentChangedError()

        def build():
            thumbnail = read_report_classification(source["classes_path"], source["valid_mask_path"], grid=grid)
            check_unchanged()
            return thumbnail

        result = use(key, build)
        check_unchanged()
        return result


def prepare_classification_thumbnail(result: ClassificationResult, cache: ThumbnailCache) -> str | None:
    if result.status != SUCCEEDED or not result.classes_path or not result.valid_mask_path:
        return None
    source = {"classes_path": result.classes_path, "valid_mask_path": result.valid_mask_path, "grid": _grid_data(result)}
    return _use_classification_thumbnail(
        source, lambda key, build: key if cache.prepare("classification", result.id, key, build) else None,
    )


def _classification_thumbnail(source, directory: Path | None, cache: ThumbnailCache | None) -> bytes:
    def use(key, build):
        classification_id = source.get("classification_id")
        if cache is not None and classification_id is not None:
            return cache.render("classification", classification_id, key, build)
        if directory is None:
            return build()
        thumbnail = read_thumbnail(directory, key)
        if thumbnail is None:
            thumbnail = build()
            save_thumbnail(directory, key, thumbnail)
        return thumbnail

    return _use_classification_thumbnail(source, use)


def verify_captured_report(snapshot: dict) -> None:
    """Verify the required sources in a worker before admitting a new operation."""
    if snapshot["transition"] is not None:
        _verify_transition(snapshot)
    missing = []
    for period, source in snapshot["periods"].items():
        try:
            path, _, _ = verify_report_original(source["original"])
            with rasterio.open(path) as original:
                if original.count < 3:
                    raise ValueError("原始影像少于三个波段")
        except (OSError, RasterioError, ValueError):
            missing.append({"period": period, "resource": "original"})
            continue
        try:
            paths = source["classes_path"], source["valid_mask_path"]
            with classification_raster_read_lock(*paths), rasterio.Env(GDAL_DISABLE_READDIR_ON_OPEN="EMPTY_DIR"):
                grid, identities = _classification_grid(source, source.get("classification_identities"))
                with rasterio.open(paths[0]) as classes, rasterio.open(paths[1]) as valid:
                    check_report_classification_grid(classes, valid, grid)
                    for raster in (classes, valid):
                        raster.read(1, window=raster.block_window(1, 0, 0))
                if _classification_identity(source) != identities:
                    raise ContentChangedError()
        except TimeoutError as exc:
            raise _classification_busy() from exc
        except (OSError, RasterioError, ValueError):
            missing.append({"period": period, "resource": "mask"})
        else:
            source["classification_identities"] = identities
    _raise_missing(missing)


def _read_report_period(
    snapshot: dict, period: str, thumbnail_dir: Path | None, thumbnail_cache: ThumbnailCache | None,
) -> _PeriodReport:
    source = snapshot["periods"][period]
    try:
        original, crs, width, height = read_original_thumbnail(
            source["original"], thumbnail_dir, thumbnail_cache=thumbnail_cache,
        )
    except (OSError, RasterioError, ValueError):
        return None, {"period": period, "resource": "original"}
    try:
        classified = _classification_thumbnail(source, thumbnail_dir, thumbnail_cache)
    except TimeoutError as exc:
        raise _classification_busy() from exc
    except (OSError, RasterioError, ValueError):
        return None, {"period": period, "resource": "mask"}
    metadata = snapshot["metadata"][period]
    return {
        **metadata, "resolution": report_resolution(metadata), "crs": format_crs_label(crs),
        "size": f"{width} × {height}", "original_image": original, "classification_png": classified,
    }, None


def render_captured_report(
    snapshot: dict, progress: Callable[[int, str], None], *, thumbnail_dir: Path | None = None,
    thumbnail_cache: ThumbnailCache | None = None, map_pair: _PeriodMapper | None = None,
) -> bytes:
    progress(20, "VERIFYING_SOURCES")
    transition = snapshot["transition"]
    report = {
        "title": "变化检测结果报告", "result_id": snapshot["result_id"], "unit": snapshot["unit"],
        "detection_time": snapshot["detection_time"], "generated_at": format_report_datetime(datetime.now(timezone.utc)),
        "matrix_m2": snapshot["matrix_m2"], "common_valid_area_m2": snapshot["common_valid_area_m2"],
        "classes": [{"id": i, "name": name} for i, name in enumerate(("其他／背景", "水系", "林地", "道路", "种植土地", "房屋建筑"))],
        "transition_png": None, "transition_legend": None, "transition_snapshot": None,
        "legacy_transition_note": "这条历史记录未保存地物类别变化图，以下仅显示已保存的变化面积矩阵。",
    }
    if transition is not None:
        paths = _verify_transition(snapshot)
        try:
            report["transition_legend"] = read_artifact_legend(paths["legend"])
            visual_png = paths["visualization_png"].read_bytes()
            with Image.open(io.BytesIO(visual_png)) as image:
                if max(image.size) > MAX_VISUAL_EDGE:
                    image.thumbnail((MAX_VISUAL_EDGE, MAX_VISUAL_EDGE), Image.Resampling.NEAREST)
                    output = io.BytesIO()
                    image.save(output, format="PNG", compress_level=1)
                    visual_png = output.getvalue()
            report["transition_png"] = visual_png
            report["transition_snapshot"] = transition["statistics"]
            classes = report["transition_legend"].get("classes", [])
            if [item["id"] for item in classes] == list(range(len(report["classes"]))):
                report["classes"] = classes
            report["legacy_transition_note"] = None
            if any(asdict(FileIdentity.from_path(path)) != transition["verified_identities"][kind]
                   for kind, path in paths.items()):
                raise ContentChangedError()
        except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
            raise _report_path_error(exc) from exc
    progress(45, "PREPARING_IMAGES")

    def read_period(period: str) -> _PeriodReport:
        return _read_report_period(snapshot, period, thumbnail_dir, thumbnail_cache)

    mapper = map if map_pair is None else map_pair
    missing = []
    for period, (data, error) in zip(_PERIODS, mapper(read_period, _PERIODS), strict=True):
        if error is not None:
            missing.append(error)
        else:
            report[period] = data
            report[f"{period}_area"] = snapshot["periods"][period]["area"]
    _raise_missing(missing)
    report["period_models"] = [snapshot["periods"][period]["model"] for period in _PERIODS]
    report["period_thresholds"] = [snapshot["periods"][period]["inference_parameters"].get("threshold") for period in _PERIODS]
    progress(80, "RENDERING_PDF")
    return build_pdf(report)


async def build_change_report(db, result_id, user_id, unit, *, task_id: UUID | None = None):
    async with legacy_pdf.track(
        db, user_id, "classification_change", str(result_id), cast(ReportUnit, unit),
        lambda: _report_history(db, user_id, result_id, unit),
    ) as generation:
        captured = await capture_report(db, user_id, str(result_id), unit)
        await db.close()
        async with heavy_tasks.slot("cpu", user_id, task_id) as slot:
            generation.checkpoint()
            generation.status = "running"
            await slot.run_sync(verify_captured_report, captured.snapshot)
            return await slot.run_sync(render_captured_report, captured.snapshot, generation.checkpoint)
