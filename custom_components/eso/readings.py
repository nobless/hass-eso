"""Normalize numeric readings received from the meter providers."""

from math import isfinite


def finite_reading(value: object) -> float | None:
    """Return a real meter value, leaving absent or invalid readings missing."""
    if not isinstance(value, (int, float, str)) or isinstance(value, bool):
        return None
    try:
        number = float(value)
    except (ValueError, OverflowError):
        return None
    return number if isfinite(number) else None
