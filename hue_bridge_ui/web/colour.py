"""Light as material (DESIGN.md "Overview" / "Colors"): every colour on a tile, orb, slider fill or
scene swatch is derived from bridge state, never chosen by the UI.

* CIE xy -> sRGB: Hue wide-gamut matrix, negatives clipped, normalised so the brightest channel is
  1 (the hue of the light, not its luminance), then sRGB gamma.
* mireds -> Kelvin (clamped 1700-6500 K) -> sRGB: Tanner Helland's approximation.
* A light picks xy when its colormode is xy, else ct, else xy, else a warm incandescent default
  (plugs and on/off lights report neither).
* A group's colour is the brightness-weighted mean of its lit lights; its luminance is their mean
  `bri / 254`. An all-off group is Matte with luminance 0.

Same maths as the approved reference `design/r2/index.html` (colour science block).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

__all__ = ["MATTE", "WARM_DEFAULT", "GroupColour", "RGB", "ct_to_rgb", "describe", "group_colour",
           "hue_name", "hue_to_xy", "is_whiteish", "kelvin", "light_rgb", "mix", "rgb_css", "xy_to_rgb"]

RGB = tuple[int, int, int]
MATTE: RGB = (42, 44, 51)          # DESIGN.md colors.matte #2A2C33
WARM_DEFAULT: RGB = (255, 196, 140)  # a plug / on-off light: incandescent


def _clamp(v: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, v))


def _round(v: float) -> int:
    """JS `Math.round` (half up), so swatches match the reference byte for byte."""
    return math.floor(v + 0.5)


def _gamma(c: float) -> float:
    return 12.92 * c if c <= 0.0031308 else 1.055 * math.pow(c, 1 / 2.4) - 0.055


def xy_to_rgb(x: float, y: float) -> RGB:
    if y <= 0:
        return WARM_DEFAULT
    z = 1 - x - y
    big_y = 1.0
    big_x, big_z = (big_y / y) * x, (big_y / y) * z
    r = big_x * 1.656492 - big_y * 0.354851 - big_z * 0.255038
    g = -big_x * 0.707196 + big_y * 1.655397 + big_z * 0.036152
    b = big_x * 0.051713 - big_y * 0.121364 + big_z * 1.011530
    r, g, b = max(0.0, r), max(0.0, g), max(0.0, b)
    m = max(r, g, b) or 1.0
    out = [_round(_clamp(_gamma(c / m), 0, 1) * 255) for c in (r, g, b)]
    return out[0], out[1], out[2]


def kelvin(ct: float) -> int:
    """Mireds -> Kelvin, rounded to 50 K for display."""
    return _round(1e6 / ct / 50) * 50


def ct_to_rgb(ct: float) -> RGB:
    k = _clamp(1e6 / ct, 1700, 6500) / 100
    if k <= 66:
        r = 255.0
        g = 99.4708025861 * math.log(k) - 161.1195681661
        b = 0.0 if k <= 19 else 138.5177312231 * math.log(k - 10) - 305.0447927307
    else:
        r = 329.698727446 * math.pow(k - 60, -0.1332047592)
        g = 288.1221695283 * math.pow(k - 60, -0.0755148492)
        b = 255.0
    out = [_round(_clamp(v, 0, 255)) for v in (r, g, b)]
    return out[0], out[1], out[2]


def _xy(state: Mapping[str, Any]) -> tuple[float, float] | None:
    xy = state.get("xy")
    if (isinstance(xy, Sequence) and len(xy) == 2
            and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in xy)):
        return float(xy[0]), float(xy[1])
    return None


def _ct(state: Mapping[str, Any]) -> float | None:
    ct = state.get("ct")
    return float(ct) if isinstance(ct, (int, float)) and not isinstance(ct, bool) and ct > 0 else None


def light_rgb(state: Mapping[str, Any]) -> RGB:
    """Colour of one light from its v1 `state` block."""
    xy, ct = _xy(state), _ct(state)
    if state.get("colormode") == "xy" and xy:
        return xy_to_rgb(*xy)
    if ct:
        return ct_to_rgb(ct)
    if xy:
        return xy_to_rgb(*xy)
    return WARM_DEFAULT


def _bri(state: Mapping[str, Any]) -> int:
    b = state.get("bri")
    return int(b) if isinstance(b, int) and not isinstance(b, bool) else 254


@dataclass(frozen=True)
class GroupColour:
    rgb: RGB
    lum: float  # 0 (all off) .. 1

    @property
    def on(self) -> bool:
        return self.lum > 0


def group_colour(states: Iterable[Mapping[str, Any]]) -> GroupColour:
    on = [s for s in states if s.get("on")]
    if not on:
        return GroupColour(MATTE, 0.0)
    acc = [0.0, 0.0, 0.0]
    w = 0.0
    for s in on:
        c, b = light_rgb(s), _bri(s) / 254
        acc = [a + ci * b for a, ci in zip(acc, c, strict=True)]
        w += b
    if w <= 0:
        return GroupColour(MATTE, 0.0)
    return GroupColour((_round(acc[0] / w), _round(acc[1] / w), _round(acc[2] / w)), w / len(on))


def hue_to_xy(h: float) -> tuple[float, float]:
    """Hue angle 0..360 (full saturation) -> CIE xy, the reference's `hueToXy` (palette colours and
    the colour slider set a real xy). Same constants as `design/r2/index.html`."""
    h = h % 360
    c, m = 1.0, 0.0
    x = c * (1 - abs(((h / 60) % 2) - 1))
    if h < 60:
        r, g, b = c, x, 0.0
    elif h < 120:
        r, g, b = x, c, 0.0
    elif h < 180:
        r, g, b = 0.0, c, x
    elif h < 240:
        r, g, b = 0.0, x, c
    elif h < 300:
        r, g, b = x, 0.0, c
    else:
        r, g, b = c, 0.0, x
    r, g, b = r + m, g + m, b + m

    def lin(u: float) -> float:
        return u / 12.92 if u <= 0.04045 else math.pow((u + 0.055) / 1.055, 2.4)
    r, g, b = lin(r), lin(g), lin(b)
    big_x = r * 0.664511 + g * 0.154324 + b * 0.162028
    big_y = r * 0.283881 + g * 0.668433 + b * 0.047685
    big_z = r * 0.000088 + g * 0.072310 + b * 0.986039
    s = big_x + big_y + big_z or 1.0
    return round(big_x / s, 4), round(big_y / s, 4)


def mix(a: RGB, b: RGB, t: float) -> RGB:
    return (_round(a[0] + (b[0] - a[0]) * t), _round(a[1] + (b[1] - a[1]) * t), _round(a[2] + (b[2] - a[2]) * t))


def rgb_css(c: RGB, a: float = 1.0) -> str:
    return f"rgba({c[0]},{c[1]},{c[2]},{round(a, 3)})"


def is_whiteish(c: RGB) -> bool:
    return max(c) - min(c) < 90


def hue_name(c: RGB) -> str:
    r, g, b = c
    mx, mn = max(c), min(c)
    if mx == mn:
        h = 0.0
    elif mx == r:
        h = (60 * ((g - b) / (mx - mn)) + 360) % 360
    elif mx == g:
        h = 60 * ((b - r) / (mx - mn)) + 120
    else:
        h = 60 * ((r - g) / (mx - mn)) + 240
    for limit, name in ((20, "red"), (45, "amber"), (70, "gold"), (160, "green"), (200, "teal"),
                        (260, "blue"), (300, "violet"), (340, "magenta")):
        if h < limit:
            return name
    return "red"


def describe(states: Sequence[Mapping[str, Any]]) -> str:
    """Plain-words colour of one or more lit lights ("2700 K warm", "amber", "mixed colours")."""
    if not states:
        return ""
    if len(states) == 1:
        s = states[0]
        c = light_rgb(s)
        ct = _ct(s)
        if s.get("colormode") == "ct" or is_whiteish(c):
            if ct is None:
                return "white"
            return f"{kelvin(ct)} K " + ("warm" if ct > 300 else "neutral" if ct > 220 else "cool")
        return hue_name(c)
    names = {"white" if is_whiteish(light_rgb(s)) else hue_name(light_rgb(s)) for s in states}
    if len(names) == 1:
        (only,) = names
        return "warm white" if only == "white" else only
    return "mixed colours" if len(names) > 3 else " · ".join(sorted(names))
