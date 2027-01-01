from datetime import datetime, timedelta, timezone
from decimal import Decimal, ROUND_HALF_UP
import re
from zoneinfo import ZoneInfo
from xml.sax.saxutils import escape

from rasterio.crs import CRS
from rasterio.errors import CRSError
from reportlab import rl_config
from reportlab.pdfbase import pdfmetrics
from reportlab.pdfbase.cidfonts import UnicodeCIDFont

# Keep the PDF streams compressed and binary. ReportLab's optional ASCII85 encoding
# can hold the GIL while processing large images and delay independent Web requests.
rl_config.useA85 = 0

FONT = "STSong-Light"
FACTORS = {"m2": Decimal("1"), "ha": Decimal("0.0001"), "km2": Decimal("0.000001")}
DECIMALS = {"m2": 2, "ha": 4, "km2": 4}
LABELS = {"m2": "平方米", "ha": "公顷", "km2": "平方公里"}

def display_text(value: str | None) -> str:
    text = "未记录" if value is None else value
    result = []
    for char in text:
        try:
            char.encode("gb2312")
        except UnicodeEncodeError:
            char = "□"
        result.append(char)
    return "".join(result)


def safe_text(value):
    return escape(display_text(None if value is None else str(value)))

def format_report_datetime(value):
    if value is None:
        return None
    if isinstance(value, datetime):
        parsed = value
    else:
        text = str(value).replace("Z", "+00:00")
        try:
            parsed = datetime.fromisoformat(text)
        except ValueError:
            return str(value)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone(timedelta(hours=8))).strftime("%Y-%m-%d %H:%M:%S")


def format_crs_label(value):
    if value is None:
        return None
    text = str(value)
    match = re.match(r'^(?:PROJCS|PROJCRS|GEOGCS|GEOGCRS)\["([^"]+)"', text)
    if match:
        return match.group(1)
    try:
        epsg = CRS.from_user_input(value).to_epsg()
    except (CRSError, ValueError):
        return text if not text.startswith(("PROJCS[", "PROJCRS[", "GEOGCS[", "GEOGCRS[")) else None
    return f"EPSG:{epsg}" if epsg is not None else text


def _format_report_number(number, decimals):
    if number == 0:
        return "0"
    quantum = Decimal(1).scaleb(-decimals)
    if number < quantum:
        return f"<{quantum:f}"
    formatted = f"{number.quantize(quantum, rounding=ROUND_HALF_UP):f}"
    if "." in formatted:
        formatted = formatted.rstrip("0").rstrip(".")
    return formatted


def format_area_m2(value, unit):
    if unit not in FACTORS:
        raise ValueError("unit 必须为 m2、ha 或 km2")
    if value is None:
        return "未记录"
    number = Decimal(str(value))
    if not number.is_finite() or number < 0:
        raise ValueError("面积必须为有限非负数")
    return _format_report_number(number * FACTORS[unit], DECIMALS[unit])

def register_font():
    if FONT not in pdfmetrics.getRegisteredFontNames():
        pdfmetrics.registerFont(UnicodeCIDFont(FONT))


import io
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet, ParagraphStyle
from reportlab.lib.units import mm
from reportlab.lib import colors
from reportlab.platypus import SimpleDocTemplate, Paragraph, Spacer, Table, TableStyle, Image, PageBreak
from PIL import Image as PILImage

PAGE_MARGIN_HORIZONTAL = 18 * mm
PAGE_MARGIN_VERTICAL = 16 * mm

def _matrix_col_widths(n_classes):
    available_width = A4[0] - 2 * PAGE_MARGIN_HORIZONTAL
    label_width = 25 * mm
    # Leave a tiny rounding margin so ReportLab's float widths cannot exceed A4.
    value_width = (available_width - label_width - 0.01) / n_classes
    return [label_width] + [value_width] * n_classes

def _table(rows, widths):
    table = Table(rows, colWidths=widths, repeatRows=1)
    table.setStyle(TableStyle([("FONTNAME",(0,0),(-1,-1),FONT),("GRID",(0,0),(-1,-1),.3,colors.grey),("BACKGROUND",(0,0),(-1,0),colors.lightgrey)]))
    return table

def _fit_image(data, max_width, max_height):
    with PILImage.open(io.BytesIO(data)) as source:
        scale = min(max_width / source.width, max_height / source.height)
        width, height = source.width * scale, source.height * scale
    return Image(io.BytesIO(data), width=width, height=height)


def _legend_table(legend, paragraph):
    rows = [[paragraph("统一图例"), paragraph("颜色"), paragraph("编码")]]
    classes = legend.get("classes", []) if isinstance(legend, dict) else []
    for item in classes:
        if not isinstance(item, dict):
            continue
        color = item.get("color") or ""
        rows.append([paragraph(item.get("name")), paragraph(color), paragraph(item.get("id"))])
    transitions = legend.get("transitions", []) if isinstance(legend, dict) else []
    for item in transitions:
        if not isinstance(item, dict):
            continue
        before = item.get("before") or {}
        after = item.get("after") or {}
        label = f"{before.get('name', '未记录')} → {after.get('name', '未记录')}"
        rows.append([paragraph(label), paragraph(item.get("color")), paragraph(item.get("code"))])
    return _table(rows, [95 * mm, 40 * mm, 30 * mm])


def _transition_stats_table(snapshot, legend, paragraph, unit):
    rows = [[paragraph("前期 → 后期"), paragraph("像素数"), paragraph(f"面积（{LABELS[unit]}）")]]
    areas = snapshot.get("transition_area_m2") if isinstance(snapshot, dict) else None
    counts = snapshot.get("transition_pixel_counts") if isinstance(snapshot, dict) else None
    transitions = legend.get("transitions", []) if isinstance(legend, dict) else []
    seen_codes = set()
    if isinstance(areas, list) and isinstance(counts, list):
        for item in transitions:
            if not isinstance(item, dict):
                continue
            code = item.get("code")
            if not isinstance(code, int) or code < 0 or code >= len(areas) or code >= len(counts):
                continue
            seen_codes.add(code)
            before = item.get("before") or {}
            after = item.get("after") or {}
            label = f"{before.get('name', '未记录')} → {after.get('name', '未记录')}"
            rows.append([paragraph(label), paragraph(counts[code]), paragraph(format_area_m2(areas[code], unit))])
        for code, (area, count) in enumerate(zip(areas, counts)):
            if code in seen_codes or (area == 0 and count == 0):
                continue
            rows.append([paragraph(f"编码 {code}"), paragraph(count), paragraph(format_area_m2(area, unit))])
    if len(rows) == 1:
        rows.append([paragraph("未记录各类地物之间的变化明细"), paragraph("0"), paragraph("0")])
    for label, key in (("未变化", "unchanged"), ("无效／NoData", "nodata")):
        value = snapshot.get(f"{key}_area_m2") if isinstance(snapshot, dict) else None
        count = snapshot.get(f"{key}_pixel_count") if isinstance(snapshot, dict) else None
        rows.append([paragraph(label), paragraph(count), paragraph(format_area_m2(value, unit))])
    return _table(rows, [95 * mm, 30 * mm, 40 * mm])


def _image_grid(report, paragraph):
    rows = []
    for period, label in (("before", "前期"), ("after", "后期")):
        rows.append([
            [paragraph(f"{label}原始影像"), Spacer(1, 3), _fit_image(report[period]["original_image"], 78 * mm, 92 * mm)],
            [paragraph(f"{label}分类图"), Spacer(1, 3), _fit_image(report[period]["classification_png"], 78 * mm, 92 * mm)],
        ])
    table = Table(rows, colWidths=[82 * mm, 82 * mm], rowHeights=None, repeatRows=0)
    table.setStyle(TableStyle([
        ("VALIGN", (0, 0), (-1, -1), "TOP"),
        ("LEFTPADDING", (0, 0), (-1, -1), 2),
        ("RIGHTPADDING", (0, 0), (-1, -1), 2),
        ("TOPPADDING", (0, 0), (-1, -1), 2),
        ("BOTTOMPADDING", (0, 0), (-1, -1), 8),
    ]))
    return table


def build_pdf(report):
    register_font()
    styles = getSampleStyleSheet()
    body = ParagraphStyle("report-body", parent=styles["BodyText"], fontName=FONT, fontSize=9, leading=13)
    heading = ParagraphStyle("report-heading", parent=body, fontSize=13, leading=18)
    title = ParagraphStyle("report-title", parent=body, fontSize=18, leading=24)
    p = lambda value, style=body: Paragraph(safe_text(value), style)
    story = [p(report["title"], title), p(f"检测时间：{report['detection_time']} 报告生成时间：{report['generated_at']}"), Spacer(1,8), p("报告参数", heading)]
    rows = [[p("字段"),p("前期"),p("后期")]]
    for key,label in [("name","影像名称"),("capture_date","采集日期"),("satellite","卫星"),("resolution","分辨率"),("crs","坐标系"),("size","源像素宽高")]:
        rows.append([p(label),p(report["before"][key]),p(report["after"][key])])
    models = report["period_models"]
    rows.append([p("模型"), *(p(model.get("name")) for model in models)])
    rows.append([p("实际模型版本"), *(p(model.get("version")) for model in models)])
    thresholds = report["period_thresholds"]
    if any(threshold is not None for threshold in thresholds):
        rows.append([p("实际阈值"), *(p(threshold) for threshold in thresholds)])
    story.append(_table(rows,[35*mm,65*mm,65*mm]))
    story += [PageBreak(), p("两期影像与分类图", heading), _image_grid(report, p)]
    story += [PageBreak(), p("有向转移结果", heading)]
    if report.get("transition_png") is None:
        story.append(p(report.get("legacy_transition_note")))
    else:
        story += [
            p("主图、图例和统计数据都来自同一份已保存的检测结果。"),
            _fit_image(report["transition_png"], 174 * mm, 105 * mm),
            Spacer(1, 8),
            _legend_table(report["transition_legend"], p),
            Spacer(1, 8),
            _transition_stats_table(report["transition_snapshot"], report["transition_legend"], p, report["unit"]),
        ]
    story += [
        PageBreak(),
        p("面积与转移矩阵", heading),
        p(f"面积单位为{LABELS[report['unit']]}。单期面积统计整幅影像的有效区域，矩阵只统计两期共同有效的区域。"),
    ]
    rows = [[p("类别"),p("前期"),p("后期")]]
    for i,item in enumerate(report["classes"]):
        rows.append([p(item["name"]),p(format_area_m2(report["before_area"][i],report["unit"])),p(format_area_m2(report["after_area"][i],report["unit"]))])
    story += [Spacer(1,6),_table(rows,[70*mm,55*mm,55*mm]),Spacer(1,8),p(f"共同有效区域面积：{format_area_m2(report['common_valid_area_m2'],report['unit'])} {LABELS[report['unit']]}")]
    rows = [[p("前期／后期")] + [p(item["name"]) for item in report["classes"]]]
    for i,item in enumerate(report["classes"]):
        rows.append([p(item["name"])] + [p(format_area_m2(value,report["unit"])) for value in report["matrix_m2"][i]])
    story.append(_table(rows, _matrix_col_widths(len(report["classes"]))))
    output = io.BytesIO()
    def set_metadata(canvas, _document):
        canvas.setTitle(report["title"])
        canvas.setAuthor("变化检测系统")
        canvas.setSubject("变化检测结果报告")

    SimpleDocTemplate(output,pagesize=A4,rightMargin=PAGE_MARGIN_HORIZONTAL,leftMargin=PAGE_MARGIN_HORIZONTAL,topMargin=PAGE_MARGIN_VERTICAL,bottomMargin=PAGE_MARGIN_VERTICAL).build(story, onFirstPage=set_metadata)
    return output.getvalue()


def build_binary_pdf(task_id, model, periods, change_png, areas, *, unit="ha"):
    register_font()
    body = ParagraphStyle("binary-body", fontName=FONT, fontSize=10, leading=15)
    title = ParagraphStyle("binary-title", parent=body, fontSize=19, leading=25)
    heading = ParagraphStyle("binary-heading", parent=body, fontSize=13, leading=19)

    def p(value, style=body):
        return Paragraph(safe_text(value), style)

    report_title = "二值变化检测报告"
    output = io.BytesIO()
    document = SimpleDocTemplate(
        output, pagesize=A4, title=report_title, author="变化检测系统",
        leftMargin=PAGE_MARGIN_HORIZONTAL, rightMargin=PAGE_MARGIN_HORIZONTAL,
        topMargin=PAGE_MARGIN_VERTICAL, bottomMargin=PAGE_MARGIN_VERTICAL,
    )
    story = [
        p(report_title, title),
        p(f"结果编号 {task_id}　报告生成时间：{format_report_datetime(datetime.now(timezone.utc))}"),
        p(f"模型 {model.get('name') or '未记录'}　版本 {model.get('version') or '未记录'}"
          f"　阈值 {model.get('threshold') if model.get('threshold') is not None else '未记录'}"),
        Spacer(1, 8),
    ]
    if areas["change_ratio"] is None:
        story.append(p("影像的坐标信息无法用于计算变化面积"))
    else:
        ratio = _format_report_number(Decimal(str(areas["change_ratio"])) * 100, 2)
        values = [
            f"{format_area_m2(areas['changed_area_m2'], unit)} {LABELS[unit]}",
            f"{format_area_m2(areas['valid_area_m2'], unit)} {LABELS[unit]}",
            f"{ratio}%",
        ]
        story.append(_table([
            [p("变化面积"), p("共同有效面积"), p("变化占比")],
            [p(value) for value in values],
        ], [55 * mm] * 3))
    photo_cells = []
    for label, (source, png) in zip(("前期原图", "后期原图"), periods):
        photo_cells.append([
            p(label, heading), p(source["name"]), p(source["capture_date"]),
            p(f"卫星 {source.get('satellite') or '未记录'}"),
            p(f"分辨率 {source.get('resolution') or '未记录'}"),
            _fit_image(png, 76 * mm, 65 * mm),
        ])
    photos = Table([photo_cells], colWidths=[82 * mm] * 2, style=[("VALIGN", (0, 0), (-1, -1), "TOP")])
    story.extend([
        Spacer(1, 12), photos, Spacer(1, 12), p("黑白变化图", heading),
        p("白色表示变化，黑色表示未变化，灰色表示无数据。"),
        Spacer(1, 5), _fit_image(change_png, 164 * mm, 98 * mm),
    ])
    document.build(story)
    return output.getvalue()
