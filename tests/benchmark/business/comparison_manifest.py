"""Bind paired runs to the actual browser build and inputs in their manifest."""

from hashlib import file_digest
import json
from pathlib import Path


def _sha256(path):
    with path.open('rb') as stream:
        return file_digest(stream, 'sha256').hexdigest()


def load_comparison_manifest(path, dist_index, *, timeout_ms, whole_timeout_ms, whole_images):
    contents = path.read_bytes()
    manifest = json.loads(contents.decode('utf-8-sig'))
    if not isinstance(manifest, dict):
        raise ValueError('对照清单内容必须是 JSON 对象')
    timeouts = [('timeoutMs', timeout_ms), ('wholeTimeoutMs', whole_timeout_ms if whole_images is not None else None)]
    for key, timeout in timeouts:
        if timeout is not None and (type(manifest.get(key)) is not int or manifest[key] != timeout):
            raise ValueError(f'对照清单 {key} 与本轮采集参数不一致')
    if manifest.get('frontendDistIndexSha256') != _sha256(dist_index):
        raise ValueError('对照清单 frontendDistIndexSha256 与实际前端构建不一致')
    if whole_images is not None:
        recorded_images = manifest.get('wholeInput')
        if not isinstance(recorded_images, list) or len(recorded_images) != len(whole_images):
            raise ValueError('对照清单 wholeInput 必须依次列出前期和后期整图')
        for index, (record, image) in enumerate(zip(recorded_images, whole_images, strict=True)):
            recorded_path = record.get('path') if isinstance(record, dict) else None
            if not isinstance(recorded_path, str) or Path(recorded_path).resolve() != image.resolve():
                raise ValueError(f'对照清单 wholeInput[{index}].path 与本轮原图不一致，请核对前后期顺序')
            if type(record.get('bytes')) is not int or record['bytes'] != image.stat().st_size:
                raise ValueError(f'对照清单 wholeInput[{index}].bytes 与本轮原图不一致')
            if record.get('sha256') != _sha256(image):
                raise ValueError(f'对照清单 wholeInput[{index}].sha256 与本轮原图不一致')
    return contents
