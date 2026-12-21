import os
from pathlib import Path


def artifact_root() -> Path:
    return Path(os.environ.get("CHANGE_RESULT_ARTIFACT_DIR", "uploads/change_result_artifacts"))


def snapshot_root() -> Path:
    return Path(os.environ.get("CHANGE_INPUT_SNAPSHOT_DIR", "uploads/change_input_snapshots"))


def resolve_artifact_file(result_id: int, filename: str) -> Path | None:
    root = artifact_root().resolve()
    directory = (root / str(result_id)).resolve()
    path = (directory / filename).resolve()
    if directory.parent != root or path.parent != directory or not path.is_file():
        return None
    return path


def comparison_cleanup_directories(result_id: int) -> tuple[Path, Path]:
    if type(result_id) is not int or result_id <= 0:
        raise ValueError("非法分类对比结果 ID")
    return artifact_root().resolve() / str(result_id), snapshot_root().resolve() / str(result_id)
