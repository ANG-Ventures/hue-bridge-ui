"""Capacity from live `/capabilities` with the reserve floor.

No hard-coded caps: `total`/`available` always come from the bridge. The reserve
is the floor Hue Bridge UI leaves free so iConnectHue can still save.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

__all__ = ["RESERVE", "CapacityRow", "capacity_rows"]

RESERVE: Mapping[str, int] = {"rules": 5, "schedules": 2, "sensors": 5, "resourcelinks": 2, "scenes": 5}


@dataclass(frozen=True)
class CapacityRow:
    cls: str
    total: int | None
    available: int | None
    reserve: int

    @property
    def usable(self) -> int | None:
        """What Hue Bridge UI may still create: available − reserve (never below 0)."""
        return None if self.available is None else max(0, self.available - self.reserve)

    @property
    def under_reserve(self) -> bool:
        return self.available is not None and self.available < self.reserve

    @property
    def used_pct(self) -> int | None:
        if self.total in (None, 0) or self.available is None:
            return None
        return round(100 * (self.total - self.available) / self.total)


def _int(v: Any) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def capacity_rows(caps: Mapping[str, Any] | None) -> list[CapacityRow]:
    rows = []
    for cls, reserve in RESERVE.items():
        entry = (caps or {}).get(cls)
        e = entry if isinstance(entry, Mapping) else {}
        rows.append(CapacityRow(cls, _int(e.get("total")), _int(e.get("available")), reserve))
    return rows
