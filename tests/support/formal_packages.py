"""Optional ZIP inputs for platform validation of external releases."""
import os
from pathlib import Path

import pytest


@pytest.fixture(scope="module")
def formal_package_path():
    if "WORKER_XCEPTION_PACKAGE" not in os.environ:
        pytest.skip("需显式指定 build_deeplab_xception_package 生成的正式生产权重包")
    return Path(os.environ["WORKER_XCEPTION_PACKAGE"])


@pytest.fixture(scope="module")
def formal_lcd_package():
    if "WORKER_LCD_PACKAGE" not in os.environ:
        pytest.skip("需显式指定 build_lcd_net_package 生成的 LCD-Net 正式包")
    return Path(os.environ["WORKER_LCD_PACKAGE"])
