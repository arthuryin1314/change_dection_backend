import hashlib
import os
from collections.abc import Callable
from contextlib import contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from zipfile import ZIP_DEFLATED, ZipFile

from services.change.downloads import ChangeZipSource
from services.exports import storage


MISSING_PRODUCT = "已打包的 ZIP 文件不可用，请重新打包。"
CHUNK_BYTES = 1024 * 1024
PROGRESS_SECONDS = 0.5


def product(export_id: int) -> Path:
    return Path(os.environ.get("CHANGE_ZIP_EXPORT_DIR", "uploads/change_zip_exports")).resolve() / str(export_id) / "result.zip"


@contextmanager
def prepare(export_id: int, source: ChangeZipSource, progress: Callable[[int], None]):
    final = product(export_id)
    existing = storage.recover_product(final)
    if existing is not None:
        yield storage.PreparedProduct(*existing)
        return
    storage.remove_staging(final.parent)
    paths = source.files(verify=True)
    expected_hashes = source.saved_hashes()
    sizes = {name: path.stat().st_size for name, path in paths.items()}
    total = sum(sizes.values())
    processed = 0
    last_update = monotonic()
    final.parent.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix=".staging-", dir=final.parent) as stage:
        staged = Path(stage) / final.name
        with staged.open("wb") as target:
            with ZipFile(target, "w", compression=ZIP_DEFLATED) as archive:
                for name, path in paths.items():
                    digest = hashlib.sha256()
                    with path.open("rb") as stream, archive.open(name, "w", force_zip64=True) as entry:
                        while chunk := stream.read(CHUNK_BYTES):
                            entry.write(chunk)
                            digest.update(chunk)
                            processed += len(chunk)
                            now = monotonic()
                            if now - last_update >= PROGRESS_SECONDS:
                                progress(min(99, processed * 100 // total))
                                last_update = now
                    if name in expected_hashes and digest.hexdigest() != expected_hashes[name]:
                        raise OSError(f"打包期间源文件发生变化：{name}")
            target.flush()
            os.fsync(target.fileno())
        if processed != total:
            raise OSError("打包期间源文件大小发生变化")
        progress(99)
        with ZipFile(staged) as archive:
            if archive.namelist() != list(paths) or archive.testzip() is not None:
                raise ValueError("生成的 ZIP 文件不完整")
        yield storage.prepare_product(staged, final)
