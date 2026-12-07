from __future__ import annotations

import json
import math
from decimal import Decimal
from typing import Any


def _string(value: str) -> str:
    try:
        value.encode("utf-8")
    except UnicodeEncodeError as exc:
        raise ValueError("JCS strings must contain valid Unicode") from exc
    return json.dumps(value, ensure_ascii=False)


def _number(value: int | float) -> str:
    number = float(value)
    if not math.isfinite(number):
        raise ValueError("JCS numbers must be finite")
    if number == 0:
        return "0"

    rendered = repr(number).lower()
    if 1e-6 <= abs(number) < 1e21:
        fixed = format(Decimal(rendered), "f")
        return fixed.rstrip("0").rstrip(".") if "." in fixed else fixed

    mantissa, exponent = rendered.split("e")
    if mantissa.endswith(".0"):
        mantissa = mantissa[:-2]
    exponent_value = int(exponent)
    sign = "+" if exponent_value >= 0 else "-"
    return f"{mantissa}e{sign}{abs(exponent_value)}"


def _serialize(value: Any) -> str:
    if value is None:
        return "null"
    if value is True:
        return "true"
    if value is False:
        return "false"
    if isinstance(value, str):
        return _string(value)
    if isinstance(value, (int, float)):
        return _number(value)
    if isinstance(value, list):
        return "[" + ",".join(_serialize(item) for item in value) + "]"
    if isinstance(value, dict):
        if any(not isinstance(key, str) for key in value):
            raise TypeError("JCS object keys must be strings")
        keys = sorted(value, key=lambda key: key.encode("utf-16-be"))
        return "{" + ",".join(f"{_string(key)}:{_serialize(value[key])}" for key in keys) + "}"
    raise TypeError(f"unsupported JCS value type: {type(value).__name__}")


def canonical_json(value: Any) -> str:
    return _serialize(value)
