import os
from collections.abc import Callable
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from tempfile import TemporaryDirectory

from schemas.exports.pdf import PdfSource
from services.exports import storage
from utils.content_hash import ContentHash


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


def recover_product(export_id: int) -> tuple[ContentHash, datetime] | None:
    return storage.recover_product(product(export_id))


@contextmanager
def prepare(
    export_id: int, render: Callable[[], bytes], progress: Callable[[int, str], None],
):
    # A matching receipt and PDF can be recovered even if the source later disappeared.
    existing = recover_product(export_id)
    if existing is not None:
        yield storage.PreparedProduct(*existing)
        return
    final = product(export_id)
    storage.remove_staging(final.parent)
    final.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".staging-", dir=final.parent) as stage_name:
        stage = Path(stage_name)
        data = render()
        if not data.startswith(b"%PDF-") or not data.rstrip().endswith(b"%%EOF"):
            raise ValueError("生成的 PDF 文件不完整。")
        progress(95, "SAVING")
        staged_pdf = stage / final.name
        _write(staged_pdf, data)
        yield storage.prepare_product(staged_pdf, final)


def _write(path: Path, data: bytes) -> None:
    with path.open("wb") as stream:
        stream.write(data)
        stream.flush()
        os.fsync(stream.fileno())
