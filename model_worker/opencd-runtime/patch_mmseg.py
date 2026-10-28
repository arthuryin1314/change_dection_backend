"""Explicit compatibility exception for the tested mmcv-lite 2.2.0 path.

MMSeg 1.2.2 rejects MMCV >=2.2 at import time. This image permits exactly
the selected 2.2.0 lite release; real HANet and Changer inference is required
to approve the resulting image. This does not supply compiled operators.
"""
import importlib.metadata
import importlib.util
from pathlib import Path

assert importlib.metadata.version("mmsegmentation") == "1.2.2"
assert importlib.metadata.version("mmcv-lite") == "2.2.0"
path = Path(importlib.util.find_spec("mmseg").origin)
source = path.read_text(encoding="utf-8")
old = "MMCV_MAX = '2.2.0'"
assert source.count(old) == 1, "MMSeg version gate changed; review compatibility explicitly"
path.write_text(source.replace(old, "MMCV_MAX = '2.3.0'"), encoding="utf-8")
print("Explicit compatibility exception: MMSeg 1.2.2 permits MMCV-lite 2.2.0; compiled ops remain unavailable")
