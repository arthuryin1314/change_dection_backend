import os
from pathlib import Path


def artifact_root() -> Path:
    return Path(os.environ.get("CHANGE_RESULT_ARTIFACT_DIR", "uploads/change_result_artifacts"))


def snapshot_root() -> Path:
    return Path(os.environ.get("CHANGE_INPUT_SNAPSHOT_DIR", "uploads/change_input_snapshots"))
