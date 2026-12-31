import io
from datetime import datetime, timezone
from pathlib import Path
from uuid import UUID

from PIL import Image
from rasterio.errors import RasterioError

from crud.change import results as change_crud
from crud.identification import results as classification_crud
from crud.image import records as image_crud
from models.change_results import ChangeResult
from schemas.change.contracts import REPORT_UNITS
from schemas.change.status import MappingStatus, SUCCEEDED
from schemas.image.resolution import read_resolution
from services.change.artifact_access import check_mapping_access, readable_artifact_path, verify_legacy_artifact_metadata
from services.change.artifacts import MAX_VISUAL_EDGE, read_artifact_legend, read_artifact_visualization
from services.change.errors import ChangeResultError
from services.resource.heavy_tasks import HeavyTaskSlot, heavy_tasks
from utils.report.images import read_report_classification, read_report_rgb
from utils.report.pdf import build_pdf, format_crs_label, format_report_datetime
from utils.gis.classification_area import validate_class_area_m2
from utils.gis.classification_result_lock import classification_raster_read_lock
from utils.gis.classification_storage import saved_raster_grid


_MISSING_REPORT_ITEMS = "报告所需资料不全，请关闭预览核对原检测结果"
_UNREADABLE_MAPPING = "变化图暂时无法读取，报告尚未生成。请稍后核对结果。"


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
    snapshot_area = snapshot.get('class_area_m2')
    if _valid_area(snapshot_area):
        return snapshot_area
    classification_area = getattr(classification, 'class_area_m2', None)
    if _valid_area(classification_area):
        return classification_area
    return None


def _format_image_resolution(image) -> str | None:
    horizontal, vertical = read_resolution(image.resolution, image.resolution_x, image.resolution_y)
    if horizontal is None or vertical is None:
        return None
    axes = (horizontal,) if horizontal == vertical else (horizontal, vertical)
    resolution = " × ".join(format(value, ".4f").rstrip("0").rstrip(".") for value in axes)
    return f"{resolution} 米/像素"


def _validate_image_identity(snapshot, classification, period):
    snapshot_hash = snapshot.get('image_content_sha256')
    classification_hash = getattr(classification, 'image_content_sha256', None)
    if snapshot_hash is not None and classification_hash is not None and snapshot_hash != classification_hash:
        return {"period": period, "resource": "image"}
    return None


def _read_artifact_image(path):
    with read_artifact_visualization(path) as image:
        image.thumbnail((MAX_VISUAL_EDGE, MAX_VISUAL_EDGE), Image.Resampling.NEAREST)
        output = io.BytesIO()
        image.save(output, format="PNG", optimize=True)
    return output.getvalue()


def _load_transition_artifact(row):
    missing = [{"resource": "transition_artifact"}]
    try:
        if not isinstance(row.transition_snapshot, dict):
            raise ChangeResultError(404, "转移统计来源不完整")
        readable_artifact_path(row.id, row.artifact_metadata, "transition_geotiff", saved_raster_grid(row), verify_all=True)
        image_path = readable_artifact_path(row.id, row.artifact_metadata, "visualization_png", None, verify_all=True)
        legend_path = readable_artifact_path(row.id, row.artifact_metadata, "legend", None, verify_all=True)
        legend = read_artifact_legend(legend_path)
        image = _read_artifact_image(image_path)
    except (OSError, ValueError, SyntaxError, Image.DecompressionBombError) as exc:
        raise ReportError(409, _UNREADABLE_MAPPING, missing, error_code="CHANGE_MAPPING_UNREADABLE") from exc
    except ChangeResultError as exc:
        if (exc.data or {}).get("artifact_status") == "UNREADABLE":
            raise ReportError(409, _UNREADABLE_MAPPING, missing, error_code="CHANGE_MAPPING_UNREADABLE") from exc
        raise ReportError(409, "变化图资料缺失，需补齐变化图后才能生成报告。",
                          missing, error_code="CHANGE_MAPPING_MISSING") from exc
    return image, legend, row.transition_snapshot


async def _resolve_report_period(db, name, row, user_id):
    snapshot = getattr(row, f"{name}_snapshot") or {}
    source = snapshot.get("source") or {}
    image_ref = source.get("image") or {}
    image_id = snapshot.get("source_image_id") or image_ref.get("id")
    classification_id = snapshot.get("result_id")
    classification = await classification_crud.get_result_by_id(db, classification_id, user_id) if classification_id else None
    image = await image_crud.get_image_by_id(db, image_id, user_id) if image_id else None
    if classification is None or classification.status != "SUCCEEDED":
        return None, {"period": name, "resource": "classification"}
    identity_error = _validate_image_identity(snapshot, classification, name)
    if identity_error is not None:
        return None, identity_error
    if image is None or image.img_path is None or not Path(image.img_path).is_file():
        return None, {"period": name, "resource": "original"}
    if not classification.classes_path or not classification.valid_mask_path:
        return None, {"period": name, "resource": "mask"}
    area = _resolve_area(snapshot, classification)
    if area is None:
        return None, {"period": name, "resource": "area"}
    return (snapshot, classification, image, area), None


async def build_change_report(db, result_id, user_id, unit, *, task_id: UUID | None = None):
    # Reject requests waiting on the map before joining the same CPU queue as mapping.
    row, mapping = await _report_history(db, result_id, user_id, unit)
    if mapping != "LEGACY_NO_MAP":
        try:
            await verify_legacy_artifact_metadata(db, row)
        except ChangeResultError as exc:
            raise ReportError(exc.status, str(exc), **(exc.data or {})) from exc
    await db.close()
    async with heavy_tasks.slot("cpu", user_id, task_id) as slot:
        return await _build_change_report(db, result_id, user_id, unit, slot)


async def _report_history(db, result_id, user_id, unit) -> tuple[ChangeResult, MappingStatus]:
    row = await change_crud.get_history_by_id(db, result_id, user_id)
    if row is None:
        raise ReportError(404, "历史记录不存在或无权访问", error_code="NOT_FOUND")
    if row.matrix_m2 is None or row.calculated_at is None:
        raise ReportError(409, "历史结果数据不完整，无法生成报告。请联系开发人员", error_code="RESULT_INCOMPLETE", status="INCOMPLETE")
    # Preserve the order of history lookup errors and invalid report units.
    if unit not in REPORT_UNITS:
        raise ReportError(422, "请选择平方米、公顷或平方千米作为面积单位", error_code="INVALID_FIELD", field="unit")
    try:
        mapping = check_mapping_access(row, "report")
    except ChangeResultError as exc:
        raise ReportError(exc.status, str(exc), **(exc.data or {})) from exc
    return row, mapping


async def _build_change_report(db, result_id, user_id, unit, slot: HeavyTaskSlot):
    row, mapping = await _report_history(db, result_id, user_id, unit)
    periods = {}
    missing = []
    for name in ("before", "after"):
        period, error = await _resolve_report_period(db, name, row, user_id)
        if error is not None:
            missing.append(error)
        else:
            periods[name] = period
    if missing:
        if all(item["resource"] == "area" for item in missing):
            raise ReportError(409, "单期面积统计未保存或不完整，无法生成报告。请核对两期的面积统计", missing)
        raise ReportError(409, _MISSING_REPORT_ITEMS, missing)
    # All report fields are loaded. Detach the rows and return the read connection before raster I/O.
    await db.close()

    def render():
        transition_artifact = None if mapping == "LEGACY_NO_MAP" else _load_transition_artifact(row)
        report = {
            "title": "变化检测结果报告",
            "result_id": row.id,
            "detection_time": format_report_datetime(row.calculated_at),
            "generated_at": format_report_datetime(datetime.now(timezone.utc)),
            "unit": unit,
            "model": None,
            "matrix_m2": row.matrix_m2,
            "common_valid_area_m2": row.common_valid_area_m2,
            "classes": [{"id": i, "name": name} for i, name in enumerate(("其他／背景", "水系", "林地", "道路", "种植土地", "房屋建筑"))],
            "transition_png": None,
            "transition_legend": None,
            "transition_snapshot": None,
            "legacy_transition_note": "这条历史记录未保存地物类别变化图，以下仅显示已保存的变化面积矩阵。",
        }
        if transition_artifact is not None:
            report["transition_png"], report["transition_legend"], report["transition_snapshot"] = transition_artifact
            classes = report["transition_legend"].get("classes", [])
            if [item["id"] for item in classes] == list(range(len(report["classes"]))):
                report["classes"] = classes
            report["legacy_transition_note"] = None
        for name, (_, classification, image, _) in periods.items():
            try:
                original = read_report_rgb(image.img_path)
            except (OSError, RasterioError, ValueError):
                missing.append({"period": name, "resource": "original"})
                continue
            try:
                with classification_raster_read_lock(classification.classes_path, classification.valid_mask_path):
                    classified = read_report_classification(
                        classification.classes_path, classification.valid_mask_path, grid=saved_raster_grid(classification),
                    )
            except TimeoutError as exc:
                raise ReportError(
                    409, "分类图暂时打不开，报告尚未生成。请稍后点“重试”。",
                    error_code="RESOURCE_BUSY", status=SUCCEEDED, retryable=True, auto_retry=False, actions=["retry"],
                ) from exc
            except (OSError, RasterioError, ValueError):
                missing.append({"period": name, "resource": "mask"})
                continue
            report[name] = {
                "original_png": original,
                "classification_png": classified,
                "name": image.image_name,
                "capture_date": image.capture_date.isoformat() if image.capture_date is not None else None,
                "satellite": image.satellite,
                "resolution": _format_image_resolution(image),
                "crs": format_crs_label(classification.crs),
                "size": f"{classification.raster_width} × {classification.raster_height}",
            }
        if missing:
            raise ReportError(409, _MISSING_REPORT_ITEMS, missing)
        report["before_area"] = periods["before"][3]
        report["after_area"] = periods["after"][3]
        report["model"] = ((periods["before"][0].get("source") or {}).get("model") or {}).get("name")
        return build_pdf(report)

    return await slot.run_sync(render)
