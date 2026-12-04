"""Effect specifications: pure, typed, immutable data.

Two families. Host-streamed (`Residency.host`): `Candle` and `PaletteCycle`, rendered by
`hue_bridge_ui/stream/` at 25 frames/s over the Entertainment API. Bridge-resident
(`Residency.bridge`): `Sequence`, compiled into an `ours` CLIP sensor + staged rules.

    Target       (bridge_id, lights: 1..10 for host)
    Candle       (colour: xy, band: (bri_lo, bri_hi), flicker_s: 0.05..1.0)
    PaletteCycle (palette: 2..8 xy, period_s: 2..600, band, order: sequence|random, spread: together|offset)
    Sequence     (steps: 2..16 of Step(xy+bri | ours scene id), dwell_s: 2..3600, fade_s: 0..dwell_s,
                  order: sequence|shuffled, loop: bool, target_group)

Every parameter name and default here is ours (clean-room). Nothing here knows about
bridges, addresses or ownership (`model/` imports no bridge/writer/backend/stream code). Bounds are
checked at construction; `effect_from_json` refuses unknown keys at any level.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, fields
from enum import StrEnum
from typing import Any, TypeAlias

__all__ = [
    "BRI_MAX", "BRI_MIN", "Candle", "Effect", "EffectError", "HOST_MAX_LIGHTS", "Order", "PaletteCycle", "Residency",
    "Sequence", "Spread", "Step", "Target", "effect_from_json", "effect_to_json", "residency",
]

BRI_MIN, BRI_MAX = 1, 254
HOST_MAX_LIGHTS = 10  # vendor-documented streaming limit
_BRIDGE_ID = re.compile(r"^[0-9A-F]{16}$")
_LIGHT_ID = re.compile(r"^[1-9][0-9]{0,31}$")
_SCENE_ID = re.compile(r"^[A-Za-z0-9_-]{1,32}$")


class EffectError(ValueError):
    """The effect spec is not well-formed (independent of any bridge)."""


class Residency(StrEnum):
    host = "host"  # runs on Hue Bridge UI; stops if Hue Bridge UI stops
    bridge = "bridge"  # stored on the bridge; keeps running without Hue Bridge UI


class Order(StrEnum):
    sequence = "sequence"  # host + bridge
    random = "random"  # host only: seeded PRNG, seed in effect_intent
    shuffled = "shuffled"  # bridge only: compile-time permutation, shown


class Spread(StrEnum):
    together = "together"
    offset = "offset"


XY: TypeAlias = tuple[float, float]
Band: TypeAlias = tuple[int, int]


def _num(v: object) -> bool:
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        return False
    try:
        return math.isfinite(v)
    except OverflowError:  # an int too large for a float (10**400): not a usable number
        return False


def _xy(v: object, what: str) -> None:
    if not (isinstance(v, tuple) and len(v) == 2 and all(_num(c) and 0.0 <= float(c) <= 1.0 for c in v)):
        raise EffectError(f"{what}: xy must be two numbers in 0..1")


def _band(v: object) -> None:
    ok = isinstance(v, tuple) and len(v) == 2 and all(isinstance(b, int) and not isinstance(b, bool) for b in v)
    if not ok or not BRI_MIN <= v[0] <= v[1] <= BRI_MAX:  # type: ignore[index]
        raise EffectError(f"band: ({BRI_MIN} <= lo <= hi <= {BRI_MAX})")


def _range(v: object, lo: float, hi: float, what: str) -> None:
    if not (_num(v) and lo <= float(v) <= hi):  # type: ignore[arg-type]
        raise EffectError(f"{what}: {lo}..{hi}")


@dataclass(frozen=True, slots=True)
class Target:
    """One bridge and an ordered, duplicate-free set of v1 light ids."""

    bridge_id: str
    lights: tuple[str, ...]

    def __post_init__(self) -> None:
        if not _BRIDGE_ID.match(self.bridge_id):
            raise EffectError(f"bridge_id {self.bridge_id!r} is not a 16-hex bridge id")

    def check(self, res: Residency) -> None:
        """Refuse a light set this residency cannot run. Host: 1..10 lights."""
        for lid in self.lights:
            if not _LIGHT_ID.match(lid):
                raise EffectError(f"light id {lid!r}")
        if len(set(self.lights)) != len(self.lights):
            raise EffectError("duplicate light in target")
        if res is Residency.host and not 1 <= len(self.lights) <= HOST_MAX_LIGHTS:
            raise EffectError(f"host effects drive 1..{HOST_MAX_LIGHTS} lights")
        return None


@dataclass(frozen=True, slots=True)
class Candle:
    colour: XY
    band: Band
    flicker_s: float

    def __post_init__(self) -> None:
        _xy(self.colour, "colour")
        _band(self.band)
        _range(self.flicker_s, 0.05, 1.0, "flicker_s")


@dataclass(frozen=True, slots=True)
class PaletteCycle:
    palette: tuple[XY, ...]
    period_s: float
    band: Band
    order: Order = Order.sequence
    spread: Spread = Spread.together

    def __post_init__(self) -> None:
        if not (isinstance(self.palette, tuple) and 2 <= len(self.palette) <= 8):
            raise EffectError("palette: 2..8 colours")
        for i, c in enumerate(self.palette):
            _xy(c, f"palette[{i}]")
        _range(self.period_s, 2, 600, "period_s")
        _band(self.band)
        if self.order not in (Order.sequence, Order.random):
            raise EffectError("palette order: sequence|random")
        if not isinstance(self.spread, Spread):
            raise EffectError("spread: together|offset")


@dataclass(frozen=True, slots=True)
class Step:
    """One sequence step: a colour (`xy` + `bri`) or one of our scenes, never both."""

    xy: XY | None = None
    bri: int | None = None
    scene: str | None = None

    def __post_init__(self) -> None:
        if self.scene is not None:
            if self.xy is not None or self.bri is not None or not _SCENE_ID.match(self.scene):
                raise EffectError("step: a scene id alone, or xy + bri")
            return
        if self.xy is None or self.bri is None:
            raise EffectError("step: xy + bri, or a scene id")
        _xy(self.xy, "step.xy")
        if not (isinstance(self.bri, int) and not isinstance(self.bri, bool) and BRI_MIN <= self.bri <= BRI_MAX):
            raise EffectError(f"step.bri: {BRI_MIN}..{BRI_MAX}")


@dataclass(frozen=True, slots=True)
class Sequence:
    steps: tuple[Step, ...]
    dwell_s: float
    target_group: str
    fade_s: float = 0.0
    order: Order = Order.sequence
    loop: bool = True

    def __post_init__(self) -> None:
        if not (isinstance(self.steps, tuple) and 2 <= len(self.steps) <= 16
                and all(isinstance(s, Step) for s in self.steps)):
            raise EffectError("steps: 2..16")
        _range(self.dwell_s, 2, 3600, "dwell_s")  # floor 2 s
        _range(self.fade_s, 0, float(self.dwell_s), "fade_s")
        if self.order not in (Order.sequence, Order.shuffled):
            raise EffectError("sequence order: sequence|shuffled")
        if not isinstance(self.loop, bool):
            raise EffectError("loop: bool")
        if not _LIGHT_ID.match(self.target_group) and self.target_group != "0":
            raise EffectError(f"target_group {self.target_group!r}")


Effect: TypeAlias = Candle | PaletteCycle | Sequence


def residency(spec: Effect) -> Residency:
    return Residency.bridge if isinstance(spec, Sequence) else Residency.host


_KIND: Mapping[type, str] = {Candle: "candle", PaletteCycle: "palette_cycle", Sequence: "sequence"}
_BY_KIND: Mapping[str, type] = {v: k for k, v in _KIND.items()}


def _j(v: Any) -> Any:
    if isinstance(v, StrEnum):
        return v.value
    if isinstance(v, Step):
        return {f.name: _j(getattr(v, f.name)) for f in fields(v) if getattr(v, f.name) is not None}
    if isinstance(v, tuple):
        return [_j(x) for x in v]
    return v


def effect_to_json(spec: Effect) -> dict[str, Any]:
    return {"kind": _KIND[type(spec)], **{f.name: _j(getattr(spec, f.name)) for f in fields(spec)}}


def _pair(v: Any, what: str) -> tuple[Any, Any]:
    if not isinstance(v, list) or len(v) != 2:
        raise EffectError(f"{what}: a pair")
    return (v[0], v[1])


def _step(d: Any) -> Step:
    if not isinstance(d, Mapping) or set(d) - {"xy", "bri", "scene"}:
        raise EffectError("step: unknown keys")
    return Step(_pair(d["xy"], "step.xy") if "xy" in d else None, d.get("bri"), d.get("scene"))


def effect_from_json(doc: Any) -> Effect:
    """The inverse of `effect_to_json`. Anything else raises `EffectError`, never a KeyError/TypeError."""
    if not isinstance(doc, Mapping):
        raise EffectError("effect: not an object")
    cls = _BY_KIND.get(str(doc.get("kind")))
    if cls is None:
        raise EffectError(f"effect kind {doc.get('kind')!r}")
    names = {f.name for f in fields(cls)}
    extra = set(doc) - names - {"kind"}
    if extra:
        raise EffectError(f"unknown keys {sorted(extra)}")
    try:
        if cls is Candle:
            return Candle(_pair(doc["colour"], "colour"), _pair(doc["band"], "band"), doc["flicker_s"])
        if cls is PaletteCycle:
            pal = doc["palette"]
            if not isinstance(pal, list):
                raise EffectError("palette: a list")
            return PaletteCycle(tuple(_pair(c, "palette") for c in pal), doc["period_s"], _pair(doc["band"], "band"),
                                Order(doc["order"]), Spread(doc["spread"]))
        steps = doc["steps"]
        if not isinstance(steps, list):
            raise EffectError("steps: a list")
        return Sequence(tuple(_step(s) for s in steps), doc["dwell_s"], doc["target_group"], doc["fade_s"],
                        Order(doc["order"]), doc["loop"])
    except (KeyError, ValueError, TypeError) as e:
        if isinstance(e, EffectError):
            raise
        raise EffectError(f"effect: {type(e).__name__}: {e}") from None
