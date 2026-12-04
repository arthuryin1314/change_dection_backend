from pathlib import Path

from rasterio.errors import RasterioError

from services.binary_artifacts import BinaryAreaSummary, render_binary_preview
from utils.change_report_images import read_report_rgb
from utils.change_report_pdf import build_binary_pdf
from utils.content_hash import resolve_content_sha256


class BinaryReportSourceError(ValueError):
    """An original stored with the result can no longer be read as submitted."""


def build_binary_change_report(
    task_id: str, inputs: list[dict], model: dict, result_path: Path, areas: BinaryAreaSummary,
) -> bytes:
    periods = []
    for label, source in zip(("前期", "后期"), inputs):
        path = Path(source["path"])
        mask = path.with_name(path.name + ".msk")
        try:
            mask_sha256 = resolve_content_sha256(mask).sha256 if mask.is_file() else None
            if mask_sha256 != source["mask_sha256"] or resolve_content_sha256(path).sha256 != source["sha256"]:
                raise ValueError("原始影像内容与本次检测记录不一致")
            image = read_report_rgb(path, allow_grayscale=True)
        except (OSError, RasterioError, ValueError) as exc:
            raise BinaryReportSourceError(f"{label}原图缺失、已变更或不可读取，无法生成报告") from exc
        periods.append((source, image))
    change_png = render_binary_preview(result_path, nodata_gray=207)
    return build_binary_pdf(task_id, model, periods, change_png, areas)
