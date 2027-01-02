"""Check the downloaded PDFs against #106 independently verified raster/page facts."""

from hashlib import sha256
import json
from pathlib import Path
import sys

import numpy as np
from PIL import Image
import pymupdf


def pixels(document, xref):
    image = pymupdf.Pixmap(document, xref)
    return np.frombuffer(image.samples, dtype="uint8").reshape(image.height, image.width, image.n)


def contains_row(lines, cells):
    size = len(cells)
    assert any(lines[index:index + size] == cells for index in range(len(lines) - size + 1)), cells


def verify_classification(document, lines, browser_dir, label, expected):
    assert "A1 合成地物模型" in lines and "1.0.0" in lines
    assert "前期分类图" in lines and "后期分类图" in lines and "有向转移结果" in lines
    matrix_start = lines.index("前期／后期")
    assert "矩阵只统计两期共同有效的区域。" in "".join(lines[:matrix_start])
    names = expected["classes"]
    assert lines[matrix_start + 1:matrix_start + 7] == names
    table = lines[matrix_start + 7:matrix_start + 49]
    assert len(table) == 42
    matrix_pdf = []
    for index, area in enumerate(expected["matrixM2Ideal"]):
        raw = table[index * 7:(index + 1) * 7]
        assert raw == [names[index], *map(str, area)]
        matrix_pdf.append([int(cell) for cell in raw[1:]])
    assert f'共同有效区域面积：{expected["validPixels"] * 21} 平方米' in lines
    assert "前期 → 后期" in lines
    legend = json.loads((browser_dir / (label + "-legend.json")).read_text(encoding="utf-8"))
    assert [item["code"] for item in legend["transitions"]] == expected["directedCodes"]
    for item in legend["transitions"]:
        code = item["code"]
        before, after = divmod(code, 6)
        category = names[before] + " → " + names[after]
        contains_row(lines, [category, item["color"], str(code)])
        contains_row(lines, [category, str(expected["matrixPixels"][before][after]),
                             str(expected["matrixM2Ideal"][before][after])])
    contains_row(lines, ["未变化", str(sum(expected["diagonalPixels"])), str(sum(expected["diagonalPixels"]) * 21)])
    contains_row(lines, ["无效／NoData", str(expected["nodataPixels"]), str(expected["nodataPixels"] * 21)])
    if not expected["directedCodes"]:
        assert "未记录各类地物之间的变化明细" in lines
    with Image.open(browser_dir / (label + "-visualization.png")) as preview:
        rgba = np.array(preview.convert("RGBA"))
    (transition,) = [item for page in document for item in page.get_images() if item[1] > 0]
    np.testing.assert_array_equal(pixels(document, transition[0]), rgba[:, :, :3])
    np.testing.assert_array_equal(pixels(document, transition[1])[:, :, 0], rgba[:, :, 3])
    return {"matrixCells": 36, "matrixPdfM2": matrix_pdf, "changeDirections": len(legend["transitions"]),
            "embeddedTransitionPixelDisagreements": 0, "embeddedTransitionSize": [transition[2], transition[3]]}


def verify_binary(document, lines, browser_dir, label, expected, result_id):
    assert any(result_id in line for line in lines)
    assert "模型 A1 合成二值模型 版本 1.0.0 阈值 0.25" in lines
    assert "黑白变化图" in lines and "白色表示变化，黑色表示未变化，灰色表示无数据。" in lines
    stats = [cell.replace(",", "") for cell in expected["pageStats"]]
    contains_row(lines, ["变化面积", "共同有效面积", "变化占比", *stats])
    with Image.open(browser_dir / (label + "-preview.png")) as preview:
        gray_alpha = np.array(preview.convert("LA"))
    expected_pdf = np.where(gray_alpha[:, :, 1] == 0, 207, gray_alpha[:, :, 0])
    (change,) = [item for page in document for item in page.get_images() if item[5] == "DeviceGray"]
    np.testing.assert_array_equal(pixels(document, change[0])[:, :, 0], expected_pdf)
    return {"stats": stats, "embeddedBinaryPixelDisagreements": 0, "embeddedBinarySize": [change[2], change[3]],
            "grayNoDataPixels": int((expected_pdf == 207).sum())}


def main():
    browser_dir, spatial_path, output = map(Path, sys.argv[1:])
    browser = json.loads((browser_dir / "browser.json").read_text(encoding="utf-8"))
    spatial = json.loads(spatial_path.read_text(encoding="utf-8"))
    assert browser["completed"] and spatial["runId"] == browser["runId"]
    pdfs = []
    for entry in browser["pdf"]:
        label = entry["label"]
        file = browser_dir / entry["file"]
        assert entry["matchedPreview"] and sha256(file.read_bytes()).hexdigest() == entry["sha256"]
        with pymupdf.open(file) as document:
            lines = [text.strip() for page in document for text in page.get_text().splitlines() if text.strip()]
            assert "2024-03-01" in lines and "2025-03-01" in lines
            assert any("报告生成时间" in line for line in lines)
            expected = spatial["comparisons"][label]
            if entry["source"] == "classification_change":
                details = verify_classification(document, lines, browser_dir, label, expected)
            else:
                details = verify_binary(document, lines, browser_dir, label, expected, entry["resultId"])
            images_per_page = [len(page.get_images()) for page in document]
            for index in {0, len(document) - 1}:
                document[index].get_pixmap().save(browser_dir / f"{label}-report-page-{index + 1}.png")
            pdfs.append(entry | details | {"pages": len(document), "imagesPerPage": images_per_page})
    assert {item["label"] for item in pdfs} == set(spatial["comparisons"])
    result = {"runId": browser["runId"], "pymupdf": pymupdf.VersionBind, "pdfs": pdfs}
    output.write_text(json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
