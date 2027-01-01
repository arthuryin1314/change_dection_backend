"""Check the downloaded originals, updates and rebuilt PDFs with PyMuPDF."""
import argparse
from hashlib import sha256
import json
from pathlib import Path
import re

import pymupdf


def sample(path, expectation, values, business, mode):
    with pymupdf.open(path) as report:
        text = " ".join(" ".join(page.get_text().split()) for page in report)
        generated = re.search(r"报告生成时间：\s*(\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})", text)
        assert generated is not None, path.name
        must_find = [expectation["name"], expectation["date"], "2025-03-01", "1.0.0", *business]
        missing = [needle for needle in must_find if needle not in text]
        assert not missing, (path.name, missing)
        excluded = sorted(values - {expectation["name"], expectation["date"]})
        assert not any(value in text for value in excluded), (path.name, excluded)
        images = [len(page.get_images()) for page in report]
        assert sum(images) == (5 if mode == "classification" else 3), (path.name, images)
        report[0].get_pixmap().save(path.with_suffix(".png"))
    return {
        "id": expectation["id"], "file": path.name, "sha256": sha256(path.read_bytes()).hexdigest(),
        "generatedText": generated.group(1), "pages": len(images), "imagesByPage": images,
        "found": must_find, "excluded": excluded,
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("browser", type=Path, help="browser artifact directory from the isolated workflow")
    parser.add_argument("output", type=Path, help="path for the verified workflow JSON")
    parser.add_argument("--cleanup-verified", action="store_true",
                        help="the fixture check command completed after stopping this run")
    args = parser.parse_args()
    evidence = json.loads((args.browser / "workflow.json").read_text(encoding="utf-8"))
    assert evidence["completed"] and not evidence["errors"]
    evidence["scope"] = {
        "browser": "Chrome using the built Vue application",
        "database": "Disposable local PostgreSQL with PostGIS",
        "authentication": "Two independent users logged in through the login page",
        "data": "64 × 64 GeoTIFFs and the actual detection workflows with a synthetic container boundary",
        "isolationCleanupVerified": args.cleanup_verified,
    }
    observations = {row["step"]: row["data"] for row in evidence["scenarios"]}
    for mode, business in {
        "classification": ["A1 合成地物模型", "前期分类图", "后期分类图", "面积与转移矩阵"],
        "binary": ["A1 合成二值模型", "阈值 0.25", "黑白变化图", "共同有效面积", "0.4158 公顷", "100%"],
    }.items():
        expected = evidence[mode]
        materials = {entry[key] for entry in expected.values() for key in ("name", "date")}
        files = {}
        for version, step in {
            "initial": "initial", "update": "updated", "retry": "failed-and-retried", "rebuild": "rebuilt",
        }.items():
            path = args.browser / f"{mode}-{version}.pdf"
            entry = sample(path, expected[version], materials, business, mode)
            assert entry["sha256"] == observations[f"{mode}-{step}"]["sha256"]
            files[version] = entry
        assert files["rebuild"]["generatedText"] > files["initial"]["generatedText"]
        evidence[mode]["files"] = files
    args.output.write_text(json.dumps(evidence, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
