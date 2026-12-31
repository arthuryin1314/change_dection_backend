import json
import os
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from tempfile import TemporaryDirectory

from schemas.exports.pdf import PdfSource
from services.exports import storage
from utils.content_hash import ContentHash, resolve_stable_content_sha256


MISSING_PRODUCT = "已生成的 PDF 文件不可用，请核对报告。"


def export_root() -> Path:
    return Path(os.environ.get("PDF_EXPORT_DIR", "uploads/pdf_report_exports")).resolve()


def shared_thumbnail_root() -> Path:
    return export_root() / "shared-thumbnails"


def directory(export_id: int) -> Path:
    return export_root() / "products" / str(export_id)


def product(export_id: int) -> Path:
    return directory(export_id) / "report.pdf"


def thumbnail_directory(user_id: int, source: PdfSource, result_id: str) -> Path:
    return export_root() / "thumbnails" / str(user_id) / source / result_id


def remove_interrupted_thumbnails(user_id: int, source: PdfSource, result_id: str) -> None:
    for path in thumbnail_directory(user_id, source, result_id).glob("*.tmp"):
        path.unlink(missing_ok=True)


def _digest(path: Path) -> ContentHash:
    sha256, identity = resolve_stable_content_sha256(path)
    return ContentHash(sha256, identity.size, identity.mtime_ns)


def recover_product(export_id: int) -> tuple[ContentHash, datetime] | None:
    final = product(export_id)
    try:
        receipt = json.loads((final.parent / "receipt.json").read_text(encoding="utf-8"))
        content = _digest(final)
        if content.sha256 != receipt["sha256"] or content.size != receipt["size"]:
            return None
        generated_at = datetime.fromisoformat(receipt["generated_at"])
        if generated_at.tzinfo is None:
            return None
    except (OSError, ValueError, KeyError, TypeError):
        return None
    for stage in final.parent.glob(".staging-*"):
        storage.remove_directory(stage)
    return content, generated_at


def build(
    export_id: int, render: Callable[[], bytes], progress: Callable[[int, str], None],
) -> tuple[ContentHash, datetime]:
    # A matching receipt and PDF can be recovered even if the source later disappeared.
    existing = recover_product(export_id)
    if existing is not None:
        return existing
    final = product(export_id)
    storage.remove_directory(final.parent)
    final.parent.mkdir(parents=True)
    with TemporaryDirectory(prefix=".staging-", dir=final.parent) as stage_name:
        stage = Path(stage_name)
        data = render()
        if not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF"):
            raise ValueError("生成的 PDF 文件不完整。")
        progress(95, "SAVING")
        staged_pdf = stage / final.name
        _write(staged_pdf, data)
        content = _digest(staged_pdf)
        generated_at = datetime.now(timezone.utc)
        receipt = stage / "receipt.json"
        _write(receipt, json.dumps({
            "sha256": content.sha256, "size": content.size, "generated_at": generated_at.isoformat(),
        }).encode())
        os.replace(receipt, final.parent / receipt.name)
        os.replace(staged_pdf, final)
    return content, generated_at


def _write(path: Path, data: bytes) -> None:
    with path.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
