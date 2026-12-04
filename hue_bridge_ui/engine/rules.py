"""Rule semantics: the pure parts of the evaluator, re-implemented for production.

The model is `tests/compiler/rulesim.py`'s documented one, written again here so the
differential test compares two implementations, not one with itself:

  * a rule is evaluated when an attribute named in one of its conditions is in the changed set;
  * `dx` true only for an attribute changed in that very event; `eq/gt/lt` compare current values
    (bool rendered `true`/`false`, numeric compare via float, non-numeric -> false);
  * `in` against the local clock, `[W<mask>/]Thh:mm:ss/Thh:mm:ss`, wrapping midnight, the weekday mask
    tested against the day the interval STARTED;
  * `stable PT..` true when unchanged for the duration; `ddx PT..` only from its timer.
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

__all__ = ["Attr", "OPERATORS", "as_str", "attr_of", "in_window", "pt_seconds"]

Attr = tuple[str, str, str, str]  # (class, id, "state"|"config", field)
OPERATORS = frozenset({"eq", "gt", "lt", "dx", "ddx", "stable", "in", "not in"})


def pt_seconds(v: str) -> float:
    """`PThh:mm:ss` -> seconds. Raises ValueError on any other shape."""
    if not v.startswith("PT"):
        raise ValueError(f"not a PT duration: {v!r}")
    h, m, s = v[2:].split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def attr_of(address: str) -> Attr | None:
    """`/sensors/5/state/buttonevent` -> ("sensors", "5", "state", "buttonevent"); None for anything else
    (incl. `/config/localtime`, handled by `in`)."""
    parts = address.strip("/").split("/")
    if len(parts) != 4 or parts[2] not in ("state", "config"):
        return None
    if parts[2] == "config" and parts[0] != "sensors":
        return None
    return (parts[0], parts[1], parts[2], parts[3])


def as_str(v: Any) -> str:
    if isinstance(v, bool):
        return "true" if v else "false"
    return str(v)


def in_window(value: str, lt: datetime) -> bool:
    mask: int | None = None
    if value.startswith("W"):
        m, value = value[1:].split("/", 1)
        mask = int(m)
    a, b = (x.removeprefix("T") for x in value.split("/"))
    cur = lt.strftime("%H:%M:%S")
    if a <= b:
        inside = a <= cur <= b
    else:
        inside = cur >= a or cur <= b
    if not inside or mask is None:
        return inside
    day = lt - timedelta(days=1) if a > b and cur <= b else lt
    return bool(mask & (64 >> day.weekday()))
