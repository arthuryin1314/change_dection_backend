import os
from collections.abc import Sequence
from pathlib import Path

from services.resource.files import DirectorySnapshot, snapshot_directory


def classification_result_root() -> Path:
    return Path(os.environ.get("CLASSIFICATION_RESULT_DIR", "uploads/classification_results"))


def classification_cleanup_directory(result_id: str) -> Path:
    if Path(result_id).name != result_id or result_id.rstrip(" .").casefold() in {"", ".locks"}:
        raise ValueError("非法地物识别结果 ID")
    return classification_result_root().resolve() / result_id


def classification_directory_ids(artifacts: Sequence[tuple[str, str | None, str | None]]) -> set[str]:
    if not artifacts:
        return set()
    root = classification_result_root().resolve()
    directory_ids = set()
    for result_id, classes_path, mask_path in artifacts:
        directory_ids.add(result_id)
        for path in (classes_path, mask_path):
            if path is not None:
                parent = Path(path).parent.resolve()
                if parent.parent == root and parent.name.casefold() != ".locks":
                    directory_ids.add(parent.name)
    return directory_ids


def deletion_files(
    candidates: Sequence[tuple[str, str | None, str | None]], remaining: Sequence[tuple[str, str | None, str | None]],
) -> list[tuple[str, str, DirectorySnapshot | None]]:
    retained = classification_directory_ids(remaining)
    seen: set[str] = set()
    files: list[tuple[str, str, DirectorySnapshot | None]] = []
    for artifact in candidates:
        for directory_id in sorted(classification_directory_ids([artifact]) - seen):
            seen.add(directory_id)
            directory = classification_cleanup_directory(directory_id)
            if directory_id in retained:
                if directory.is_dir():
                    files.append((artifact[0], directory_id, None))
            elif (snapshot := snapshot_directory(directory))["files"]:
                files.append((artifact[0], directory_id, snapshot))
    return files
