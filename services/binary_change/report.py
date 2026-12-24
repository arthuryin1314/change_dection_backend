from pathlib import Path

from rasterio.errors import RasterioError

from models.binary_change_results import BinaryAreaSummary
from services.binary_change.artifacts import render_binary_preview
from utils.report.images import read_report_rgb
from utils.report.pdf import build_binary_pdf
from utils.content_hash import resolve_content_sha256


class BinaryReportSourceError(ValueError):
    """An original stored with the result can no longer be read as submitted."""

    def __init__(self, periods: list[str]):
        self.missing_items = [{"period": period, "resource": "original"} for period in periods]
        labels = "、".join("前期" if period == "before" else "后期" for period in periods)
        super().__init__(f"{labels}原图缺失、已变更或不可读取，无法生成报告")


def build_binary_change_report(
    task_id: str, inputs: list[dict], model: dict, result_path: Path, areas: BinaryAreaSummary, unit: str,
) -> bytes:
    periods = []
    missing = []
    for period, source in zip(("before", "after"), inputs, strict=True):
        if not source.get("path"):
            missing.append(period)
            continue
        path = Path(source["path"])
        try:
            mask = path.with_name(path.name + ".msk")
            mask_sha256 = resolve_content_sha256(mask).sha256 if mask.is_file() else None
            if mask_sha256 != source.get("mask_sha256") or resolve_content_sha256(path).sha256 != source.get("sha256"):
                raise ValueError("原始影像内容与本次检测记录不一致")
            image = read_report_rgb(path, allow_grayscale=True)
        except (OSError, RasterioError, ValueError):
            missing.append(period)
        else:
            periods.append((source, image))
    if missing:
        raise BinaryReportSourceError(missing)
    change_png = render_binary_preview(result_path, nodata_gray=207)
    return build_binary_pdf(task_id, model, periods, change_png, areas, unit=unit)
