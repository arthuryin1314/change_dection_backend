import os
from pathlib import Path


def classification_result_root() -> Path:
    return Path(os.environ.get("CLASSIFICATION_RESULT_DIR", "uploads/classification_results"))


def classification_cleanup_directory(result_id: str) -> Path:
    if Path(result_id).name != result_id or result_id.rstrip(" .").casefold() in {"", ".locks"}:
        raise ValueError("非法地物识别结果 ID")
    return classification_result_root().resolve() / result_id
