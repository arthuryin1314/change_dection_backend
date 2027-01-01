from schemas.exports.pdf import PdfSource, ReportMaterialChange
from services.exports.sources import fingerprint
from services.image.report_sources import report_resolution
from utils.report.pdf import display_text


_FIELD_LABELS = {"name": "影像名称", "capture_date": "拍摄日期", "satellite": "卫星", "resolution": "分辨率"}


def displayed_materials(source: PdfSource, metadata: dict) -> dict[str, dict[str, str]]:
    values = {}
    for period in ("before", "after"):
        image = metadata[period]
        fields = {**image, "resolution": report_resolution(image)}
        if source == "binary_change" and not fields["satellite"]:
            fields["satellite"] = None
        # ReportLab's paragraphs collapse whitespace in these plain-text fields.
        values[period] = {field: " ".join(display_text(fields[field]).split()) for field in _FIELD_LABELS}
    return values


def revision(source_key: str, materials: dict[str, dict[str, str]]) -> str:
    return fingerprint(source_key, materials)


def describe_changes(old: dict[str, dict[str, str]], current: dict[str, dict[str, str]]) -> list[ReportMaterialChange]:
    return [
        ReportMaterialChange(period=period, field=field, label=label, before=old[period][field], after=current[period][field])
        for period in ("before", "after") for field, label in _FIELD_LABELS.items()
        if old[period][field] != current[period][field]
    ]
