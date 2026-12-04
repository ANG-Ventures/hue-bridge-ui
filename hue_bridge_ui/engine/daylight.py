"""The engine's Daylight sensor producer (the bridge's built-in `Daylight` sensor, PHDL00).

The Hue bridge computes `state.daylight` from its configured location: true from sunrise + `sunriseoffset`
minutes to sunset + `sunsetoffset` minutes, false otherwise, `null` while no location is configured. Rules read
it with `eq` and trigger on it with `dx`/`ddx`. The engine reproduces that from the clock (stdlib only; the NOAA
solar-position approximation, standard refraction zenith 90.833 deg, about a minute against published tables).

Semantics:
- No location configured: `config.configured` false, `state.daylight` null, nothing evaluates (a rule reading
  `daylight eq true` is false, as on an unconfigured bridge).
- A boundary crossed between two ticks no further apart than the late grace is a live transition: the value
  changes, `lastupdated` is the tick that saw it (within the grace of the boundary) and the rules are
  evaluated (so `dx` fires).
- The first value after start, and a boundary crossed while the engine was down, the clock stepped or the gate
  was shut, is applied without evaluation (`daylight_init` / `daylight_stale` in the fire log): a transition that
  is already over is never replayed as a fresh edge, like any other missed timer.
- Latitude/longitude live only in the engine config (env), never in the stored resource or the fire log; the
  resource shows them as "none", as the bridge does.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

__all__ = ["DAYLIGHT_BODY", "DaylightConfig", "is_daylight", "sun_times", "window"]

_ZENITH = 90.833


@dataclass(frozen=True)
class DaylightConfig:
    lat: float | None = None
    lon: float | None = None
    sunriseoffset: int = 30  # minutes, the bridge default
    sunsetoffset: int = -30
    sensor_id: str = "1"  # the bridge's Daylight sensor id (carried over so rule addresses keep working)

    @property
    def configured(self) -> bool:
        return self.lat is not None and self.lon is not None


def sun_times(day: date, lat: float, lon: float) -> tuple[datetime | None, datetime | None]:
    """UTC (aware) sunrise and sunset of the given LOCAL solar day at lat/lon. None = no event that day (polar day
    or night). Both events keep their own UTC date: at eastern longitudes sunrise can fall on the previous UTC
    date, at western ones sunset on the next, so neither is wrapped into `day`: each is the signed hour angle
    applied to that day's solar noon."""
    n = day.timetuple().tm_yday
    out: list[datetime | None] = []
    for rising in (True, False):
        lng_hour = lon / 15.0
        t = n + ((6 if rising else 18) - lng_hour) / 24.0
        m = 0.9856 * t - 3.289
        lam = (m + 1.916 * math.sin(math.radians(m)) + 0.020 * math.sin(math.radians(2 * m)) + 282.634) % 360
        ra = math.degrees(math.atan(0.91764 * math.tan(math.radians(lam)))) % 360
        ra = (ra + (math.floor(lam / 90) * 90 - math.floor(ra / 90) * 90)) / 15.0
        sin_dec = 0.39782 * math.sin(math.radians(lam))
        cos_dec = math.cos(math.asin(sin_dec))
        cos_h = (math.cos(math.radians(_ZENITH)) - sin_dec * math.sin(math.radians(lat))) / (
            cos_dec * math.cos(math.radians(lat)))
        if cos_h > 1 or cos_h < -1:
            out.append(None)
            continue
        noon = (ra - 0.06571 * t - 6.622) % 24  # local mean time of solar noon (about 12)
        half = math.degrees(math.acos(cos_h)) / 15.0  # hours from solar noon to the event
        ut = (noon - half if rising else noon + half) - lng_hour  # hours from 00:00 UTC of `day`: may be <0 or >24
        out.append(datetime(day.year, day.month, day.day, tzinfo=UTC) + timedelta(hours=ut))
    return out[0], out[1]


def _polar_day(day: date, lat: float) -> bool:
    """With no sunrise/sunset: is the sun up all day (declination on the same side as the latitude)?"""
    decl = 23.44 * math.sin(math.radians(360 / 365 * (day.timetuple().tm_yday - 81)))
    return (decl > 0) == (lat > 0)


def window(at_utc: datetime, cfg: DaylightConfig) -> list[tuple[datetime, datetime]]:
    """The daylight intervals (offset-adjusted, UTC) of the days around `at_utc`."""
    assert cfg.lat is not None and cfg.lon is not None
    spans: list[tuple[datetime, datetime]] = []
    lng = timedelta(hours=cfg.lon / 15.0)
    for d in (-1, 0, 1):
        day = (at_utc + lng + timedelta(days=d)).date()  # the local (mean solar) day
        rise, sset = sun_times(day, cfg.lat, cfg.lon)
        start = datetime(day.year, day.month, day.day, tzinfo=UTC) - lng
        if rise is None or sset is None:
            if _polar_day(day, cfg.lat):
                spans.append((start, start + timedelta(days=1)))
            continue
        a, b = rise + timedelta(minutes=cfg.sunriseoffset), sset + timedelta(minutes=cfg.sunsetoffset)
        if a < b:
            spans.append((a, b))
    return spans


def is_daylight(at_utc: datetime, cfg: DaylightConfig) -> tuple[bool | None, datetime | None]:
    """(daylight, the boundary it last crossed in UTC). (None, None) when no location is configured."""
    if not cfg.configured:
        return None, None
    spans = window(at_utc, cfg)
    for a, b in spans:
        if a <= at_utc < b:
            return True, a
    last = max((b for _, b in spans if b <= at_utc), default=None)
    return False, last


DAYLIGHT_BODY = {"name": "Daylight", "type": "Daylight", "modelid": "PHDL00",
                 "manufacturername": "Signify Netherlands B.V.", "swversion": "1.0"}
