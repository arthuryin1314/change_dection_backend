import shutil
from datetime import timedelta
from pathlib import Path


RETENTION = timedelta(hours=24)


def product_matches(path: Path, size: int | None, mtime_ns: int | None) -> bool:
    try:
        info = path.stat()
        return info.st_size == size and info.st_mtime_ns == mtime_ns
    except OSError:
        return False


def remove_directory(path: Path) -> None:
    try:
        shutil.rmtree(path)
    except FileNotFoundError:
        pass
