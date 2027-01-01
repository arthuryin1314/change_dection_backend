import json
import os
import shutil
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from services.resource import files
from utils.content_hash import ContentHash, resolve_stable_content_sha256


RETENTION = timedelta(hours=24)


@dataclass(frozen=True)
class PreparedProduct:
    content: ContentHash
    generated_at: datetime
    replacements: tuple[tuple[Path, Path], ...] = ()

    def publish(self) -> None:
        for staged, final in self.replacements:
            os.replace(staged, final)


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


def remove_staging(directory: Path) -> None:
    if directory.resolve() == directory:
        for stage in directory.glob(".staging-*"):
            if stage.resolve() == stage and stage.is_dir():
                remove_directory(stage)


def remove_snapshot(directory: Path, snapshot: files.DirectorySnapshot) -> bool:
    # A withdrawn worker may have left an interrupted staging directory after the snapshot.
    # Only final versions frozen at confirmation can be removed from the product directory.
    remove_staging(directory)
    return files.remove_directory(directory, snapshot)


def _digest(path: Path) -> ContentHash:
    sha256, identity = resolve_stable_content_sha256(path)
    return ContentHash(sha256, identity.size, identity.mtime_ns)


def recover_product(final: Path) -> tuple[ContentHash, datetime] | None:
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
    remove_staging(final.parent)
    return content, generated_at


def prepare_product(staged: Path, final: Path) -> PreparedProduct:
    content = _digest(staged)
    generated_at = datetime.now(timezone.utc)
    receipt = staged.parent / "receipt.json"
    with receipt.open("w", encoding="utf-8") as stream:
        json.dump({"sha256": content.sha256, "size": content.size, "generated_at": generated_at.isoformat()}, stream)
        stream.flush()
        os.fsync(stream.fileno())
    # Publish the verified payload last. A receipt with no matching payload is not recoverable.
    return PreparedProduct(content, generated_at, ((receipt, final.parent / receipt.name), (staged, final)))
