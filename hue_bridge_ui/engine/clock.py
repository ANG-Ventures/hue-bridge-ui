"""The engine's clock ("Timers"): one interface, production and virtual.

`wall()` is unix seconds; `localtime()` is the naive local wall time in the engine zone
(`HUE_BRIDGE_UI_ENGINE_TZ`, default the process `TZ`, else UTC: `default_tz`), what `/config/localtime` and `in` windows read.
`monotonic()` arms timers. Tests inject `VirtualClock`, advanced by the engine's `advance()`.
"""

from __future__ import annotations

import os
import time
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Protocol
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

__all__ = ["DEFAULT_TZ", "Clock", "SystemClock", "VirtualClock", "default_tz"]

DEFAULT_TZ = "UTC"


def default_tz(env: Mapping[str, str] | None = None) -> str:
    """The engine zone when `HUE_BRIDGE_UI_ENGINE_TZ` is unset: the container's `TZ` when it names an IANA zone
    (a leading `:` is dropped), else UTC."""
    tz = ((os.environ if env is None else env).get("TZ") or "").strip().removeprefix(":")
    try:
        ZoneInfo(tz)
    except (ValueError, OSError, ZoneInfoNotFoundError):
        return DEFAULT_TZ
    return tz


class Clock(Protocol):
    tz: str

    def monotonic(self) -> float: ...

    def wall(self) -> float: ...

    def localtime(self) -> datetime: ...


class SystemClock:
    def __init__(self, tz: str = DEFAULT_TZ) -> None:
        self.tz = tz
        self._zone = ZoneInfo(tz)

    def monotonic(self) -> float:
        return time.monotonic()

    def wall(self) -> float:
        return time.time()

    def localtime(self) -> datetime:
        return datetime.now(self._zone).replace(tzinfo=None, microsecond=0)


class VirtualClock:
    """A clock that moves only when told to. `t0` is the local wall time at `now == 0`."""

    def __init__(self, t0: datetime = datetime(2026, 10, 31, 12, 0, 0), tz: str = DEFAULT_TZ,
                 wall0: float | None = None) -> None:
        self.tz = tz
        self.t0 = t0
        self.now = 0.0
        self.wall0 = wall0 if wall0 is not None else t0.replace(tzinfo=ZoneInfo(tz)).astimezone(UTC).timestamp()

    def monotonic(self) -> float:
        return self.now

    def wall(self) -> float:
        return self.wall0 + self.now

    def localtime(self) -> datetime:
        return self.t0 + timedelta(seconds=self.now)
