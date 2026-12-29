from decimal import Decimal
import math
import re


ResolutionValue = Decimal | float | str | None
Resolution = tuple[Decimal, Decimal]


class ImageFieldError(ValueError):
    def __init__(self, field: str, message: str):
        super().__init__(message)
        self.field = field


def _read_submitted_value(raw: str | None, field: str) -> Decimal:
    value = raw.strip() if raw is not None else ""
    if re.fullmatch(r"(?:[0-9]+(?:\.[0-9]{1,4})?|\.[0-9]{1,4})", value):
        number = Decimal(value)
        if number > 0 and math.isfinite(number):
            return number
    raise ImageFieldError(field, "请填写大于 0 的分辨率，最多四位小数，单位为米/像素")


def parse_resolution(
    scalar: str | None, horizontal: str | None, vertical: str | None, *, required: bool,
) -> Resolution | None:
    if horizontal is not None or vertical is not None:
        if scalar is not None:
            raise ImageFieldError("resolution", "请只提交横纵分辨率或旧版单值分辨率")
        return _read_submitted_value(horizontal, "resolutionX"), _read_submitted_value(vertical, "resolutionY")
    if scalar is not None:
        value = _read_submitted_value(scalar, "resolution")
        return value, value
    if required:
        raise ImageFieldError("resolutionX", "请填写横向和纵向分辨率，单位为米/像素")
    return None


def resolution_fields(resolution: Resolution) -> dict[str, Decimal | None]:
    horizontal, vertical = resolution
    return {
        "resolution": horizontal if horizontal == vertical else None,
        "resolution_x": horizontal,
        "resolution_y": vertical,
    }


def read_resolution(
    resolution: ResolutionValue,
    resolution_x: ResolutionValue,
    resolution_y: ResolutionValue,
) -> tuple[Decimal | None, Decimal | None]:
    """Read axes from either current storage or a legacy single-value record."""
    if resolution_x is None and resolution_y is None:
        value = _known_value(resolution)
        return value, value
    return _known_value(resolution_x), _known_value(resolution_y)


def _known_value(raw: ResolutionValue) -> Decimal | None:
    if raw is None:
        return None
    value = Decimal(str(raw))
    return value if math.isfinite(value) and value > 0 else None
