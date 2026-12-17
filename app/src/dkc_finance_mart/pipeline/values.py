"""Value converters shared by the QBO and Aspire flatteners. Pure Python."""

from __future__ import annotations

from datetime import date, datetime, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

MONEY = "decimal(18,2)"
QTY = "decimal(18,6)"

_CENT = Decimal("0.01")
_MICRO = Decimal("0.000001")


# -- value helpers -----------------------------------------------------------

def dig(obj: Any, path: str) -> Any:
    """Follow a dotted path through dicts; None if any step is missing."""
    cur = obj
    for part in path.split("."):
        if not isinstance(cur, dict):
            return None
        cur = cur.get(part)
    return cur


def to_decimal(value: Any, quantum: Decimal) -> Decimal | None:
    if value is None or value == "":
        return None
    try:
        return Decimal(str(value)).quantize(quantum, rounding=ROUND_HALF_UP)
    except (InvalidOperation, ValueError):
        return None


def to_date(value: Any) -> date | None:
    if not value:
        return None
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def to_timestamp(value: Any) -> datetime | None:
    """ISO-8601 with offset -> aware UTC datetime."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(str(value))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def to_bool(value: Any) -> bool | None:
    if value is None:
        return None
    if isinstance(value, bool):
        return value
    return str(value).lower() == "true"


def to_str(value: Any) -> str | None:
    if value is None:
        return None
    return str(value)
