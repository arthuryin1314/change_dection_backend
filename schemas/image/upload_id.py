import re
from typing import NewType


UploadId = NewType("UploadId", str)
_UPLOAD_ID_RE = re.compile(r"[0-9a-f]{32}")


class UploadIdError(ValueError):
    pass


def parse_upload_id(value: str) -> UploadId:
    normalized = value.strip().lower()
    if not _UPLOAD_ID_RE.fullmatch(normalized):
        raise UploadIdError("无法识别这次上传，请重新选择影像文件")
    return UploadId(normalized)


def disk_upload_id(directory_name: str) -> UploadId | None:
    # The directory name itself must be canonical, with no normalization.
    return UploadId(directory_name) if _UPLOAD_ID_RE.fullmatch(directory_name) else None
