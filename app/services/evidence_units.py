"""Conservative normalization of measured values in source text."""

import re
from decimal import Decimal


UNIT_GROUPS = {
    "cores": {"nhân": 1, "lõi": 1, "core": 1, "cores": 1},
    "bytes": {"B": 1, "KB": 1000, "MB": 1000**2, "GB": 1000**3, "TB": 1000**4,
              "KiB": 1024, "MiB": 1024**2, "GiB": 1024**3, "TiB": 1024**4},
    "seconds": {"giây": 1, "phút": 60, "giờ": 3600},
    "days": {"ngày": 1, "tuần": 7},
    "months": {"tháng": 1, "năm": 12},
    "grams": {"mg": Decimal("0.001"), "g": 1, "kg": 1000},
    "meters": {"mm": Decimal("0.001"), "cm": Decimal("0.01"), "m": 1, "km": 1000},
    "hertz": {"Hz": 1, "MHz": 1000**2, "GHz": 1000**3},
    "percent": {"%": 1},
    "currency_vnd": {"đồng": 1, "nghìn đồng": 1000, "triệu đồng": 1000000},
    **{word: {word: 1} for word in ("điểm", "máy", "người", "hồ sơ", "tín chỉ", "W", "V")},
}
UNITS = {unit.casefold(): (group, multiplier) for group, units in UNIT_GROUPS.items()
         for unit, multiplier in units.items()}
UNIT_PATTERN = "|".join(re.escape(unit) for unit in sorted(UNITS, key=len, reverse=True))
QUANTITY_IN_SENTENCE = re.compile(
    rf"(?<![\w.,+/-])(?P<value>[+-]?\d+(?:[.,]\d+)?)(?![\d.,-])"
    rf"(?:\s*(?P<unit>{UNIT_PATTERN})(?!\w)|(?P<scale>/\d+(?:[.,]\d+)?)(?!\w))", re.I,
)


def normalized_quantity(match: re.Match) -> tuple[str, Decimal]:
    value = Decimal(match["value"].replace(",", "."))
    if scale := match["scale"]:
        return scale.replace(",", "."), value
    group, multiplier = UNITS[match["unit"].casefold()]
    return group, value * multiplier
