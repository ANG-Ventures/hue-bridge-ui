"""View model for the DESIGN.md screens: bridge rows (via `StateView`) -> plain objects the
templates render. Pure: no I/O, no bridge access, no writes.

Colour reaches HTML only as class names minted by `Paint`; the page carries one `<style>` block
generated from those tokens, pinned in the response CSP by its sha256 (no inline `style=`).
"""

from __future__ import annotations

import ipaddress
import math
import re
import time
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, Protocol

from hue_bridge_ui.appname import is_ours
from hue_bridge_ui.capacity import capacity_rows
from hue_bridge_ui.core.address import Class, Resource
from hue_bridge_ui.core.scenestamp import scene_stamp
from hue_bridge_ui.core.tag import tag_of
from hue_bridge_ui.web.ingress import u
from hue_bridge_ui.web.colour import (MATTE, RGB, GroupColour, ct_to_rgb, describe, group_colour, hue_to_xy, is_whiteish,
                               kelvin, light_rgb, mix, xy_to_rgb)

__all__ = ["KINDS", "PALETTE", "SCENE_PALETTES", "SCENE_STATES", "Band", "Bridge", "Device", "Group", "House", "Light", "Paint", "Scene",
           "SceneCard", "ViewSource", "ago", "build_house", "owner_class", "paint_css", "pct", "scene_cards"]

# physical accessory kinds (DESIGN.md "Devices") and the label the UI shows
KINDS: Mapping[str, str] = {"dimmer": "Hue dimmer switch", "wall": "Hue wall switch module",
                            "dial": "Hue tap dial switch", "motion": "Hue motion sensor"}
# The scene creator's palette (DESIGN.md "Scene gallery / creator"; same 12 as the reference):
# whites by mireds, colours by hue angle -> xy. (name, ct | None, xy | None, sRGB for the swatch)
PALETTE: list[tuple[str, int | None, tuple[float, float] | None, RGB]] = [
    *((n, ct, None, ct_to_rgb(ct)) for n, ct in (("Candle", 454), ("Warm", 370), ("Neutral", 280), ("Daylight", 200),
                                                 ("Cool", 153))),
    *((n, None, hue_to_xy(h), xy_to_rgb(*hue_to_xy(h))) for n, h in (("Ember", 18), ("Gold", 42), ("Lime", 95),
                                                                    ("Teal", 175), ("Sky", 215), ("Violet", 268),
                                                                    ("Rose", 335))),
]
# `hue_bridge_ui.bridge.cache.SCENE_STATES`: the poll thread's per-scene light-state rows (web may not import bridge,
# tests/web/test_scene_cards.py pins the two equal)
SCENE_STATES = "scenelights"
SCENE_PALETTES = "scenepalettes"  # `hue_bridge_ui.bridge.cache.SCENE_PALETTES`: the v2 scene palettes, per v1 scene id
_DIMMERS = frozenset({"RWL020", "RWL021", "RWL022"})
_WALLS = frozenset({"RDM001", "RDM004"})
_DIALS = frozenset({"RDM002"})
_COMPANIONS = frozenset({"ZLLLightLevel", "ZLLTemperature", "ZLLRelativeRotary"})
# accessory -> room guess from shared name words (presentation only; the bridge has no link)
_STOP = frozenset({"switch", "dimmer", "sensor", "wall", "light", "lights", "nightstand", "motion", "tap", "dial",
                   "floodlight", "left", "right", "front", "back", "interior", "exterior", "2", "&", "and",
                   "(front)"})


class ViewSource(Protocol):
    def bridge_ids(self) -> list[str]: ...

    def items(self, bridge_id: str, cls: str) -> list[tuple[str, dict[str, Any]]]: ...

    def bridge_meta(self, bridge_id: str) -> Mapping[str, Any]: ...

    def our_key_tokens(self, bridge_id: str) -> frozenset[str]: ...


# ------------------------------------------------------------------ paint (colour -> class names)

_TOKEN = re.compile(r"^(?:c([0-9a-f]{6})|g([0-9a-f]{6})([1-9])|a([0-9a-f]{6})([1-9])|p((?:[0-9a-f]{6}[0-9][1-9]){1,16})"
                    r"|w(\d{3})|l(\d{3}))$")


def _hex(c: RGB) -> str:
    return "%02x%02x%02x" % c


def band_token(bands: Sequence[Band]) -> str:
    """The strip a scene card paints, as its CSS token: two scenes with the same token look the same."""
    return "".join(f"{'000000' if bd.keep else _hex(bd.rgb)}{0 if not bd.on else _lum_digit(bd.lum)}{min(9, bd.n)}"
                   for bd in bands[:_MAX_BANDS])


def _lum_digit(lum: float) -> int:
    return max(1, min(9, math.floor(lum * 9 + 0.5)))


class Paint:
    """Records every data-derived style a page uses and names it as a class (CSP has no inline
    style). `c-<hex>` sets `--g`; `g-<hex>-<L>` a tile/hero glow (L = luminance 1..9);
    `a-<hex>-<L>` an ambient blob; `p-<hex><L><n>...` a scene's stored colours (up to `_MAX_BANDS` bands);
    `w-<n>` a width and `l-<n>` a left offset in percent (slider fills, knobs, meters)."""

    def __init__(self) -> None:
        self.tokens: set[str] = set()

    def c(self, rgb: RGB) -> str:
        self.tokens.add("c" + _hex(rgb))
        return "c-" + _hex(rgb)

    def glow(self, gc: GroupColour) -> str:
        if not gc.on:
            return "g-off"
        d = _lum_digit(gc.lum)
        self.tokens.add(f"g{_hex(gc.rgb)}{d}")
        return f"g-{_hex(gc.rgb)}-{d}"

    def ambient(self, gc: GroupColour) -> str:
        d = _lum_digit(gc.lum)
        self.tokens.add(f"a{_hex(gc.rgb)}{d}")
        return f"a-{_hex(gc.rgb)}-{d}"

    def bands(self, bands: Sequence[Band] | None) -> str:
        """A scene's stored colours as hard-edged bands, widths by light count (`p-<hex><L><n>...`, L = brightness
        0..9 with 0 = off, n = lights 1..9; hex `000000`, which no xy/ct converts to, = "keeps its colour"); `p-none`
        when the scene's light-states are not read."""
        if not bands:
            return "p-none"
        tok = band_token(bands)
        self.tokens.add("p" + tok)
        return "p-" + tok

    def w(self, percent: float) -> str:
        n = max(0, min(100, math.floor(percent + 0.5)))
        self.tokens.add(f"w{n:03d}")
        return f"w-{n}"

    def l(self, percent: float) -> str:  # noqa: E743 - "left", paired with w()
        n = max(0, min(100, math.floor(percent + 0.5)))
        self.tokens.add(f"l{n:03d}")
        return f"l-{n}"

    def css(self) -> str:
        return paint_css(sorted(self.tokens))


def _rgba(c: RGB, a: float) -> str:
    return f"rgba({c[0]},{c[1]},{c[2]},{round(a, 3)})"


BAND_FLOOR_PCT = 12  # a strip band is never narrower than this, so one light's colour stays visible


def band_widths(counts: Sequence[int]) -> list[float]:
    """Percent widths of a strip's bands, in order: each its share of the lights, but none under
    `BAND_FLOOR_PCT`; the width that lifts small bands comes off the wider ones in proportion to their size,
    so the total stays 100. Equal widths when the floor cannot fit every band."""
    k = len(counts)
    if k == 0:
        return []
    if k * BAND_FLOOR_PCT > 100:
        return [100 / k] * k
    total = sum(counts)
    floored: set[int] = set()
    while True:  # a band scaled below the floor joins the floored set; at most k rounds
        free = [i for i in range(k) if i not in floored]
        left = 100 - BAND_FLOOR_PCT * len(floored)
        free_total = sum(counts[i] for i in free)
        widths = [BAND_FLOOR_PCT if i in floored else counts[i] / free_total * left for i in range(k)]
        low = {i for i in free if widths[i] < BAND_FLOOR_PCT}
        if not low:
            return [float(w) for w in widths]
        floored |= low


def _band_rule(tok: str) -> str:
    """Hard stops left to right, each band as wide as its share of the lights with a `BAND_FLOOR_PCT` floor
    (`band_widths`). A lit band is its colour dimmed toward Night by brightness (full at 100 %, about half at
    1 %); an off band is Matte. A soft top sheen keeps the strip reading as light, not paint."""
    night: RGB = (8, 9, 14)
    parts = [(tok[i:i + 6], int(tok[i + 6]), int(tok[i + 7])) for i in range(0, len(tok), 8)]
    widths = band_widths([n for _, _, n in parts])
    stops: list[str] = []
    hatch: list[tuple[float, float]] = []
    at = 0.0
    for (hx, d, _n), width in zip(parts, widths):
        c: RGB = (int(hx[0:2], 16), int(hx[2:4], 16), int(hx[4:6], 16))
        end = at + width
        a, z = round(at, 2), round(end, 2)
        if hx == "000000":  # keeps its colour: a neutral hatch, brightness-free (repeating stops inside the band)
            stops.append(f"#5b5850 {a}% {z}%")
            hatch.append((a, z))
        else:
            shade = MATTE if d == 0 else mix(c, night, (9 - d) / 9 * .5)
            stops.append(f"#{_hex(shade)} {a}% {z}%")
        at = end
    # one hatch layer per keep band, sized and placed over that band only (x% of a w%-wide layer: a / (100 - w))
    hatched = "".join(
        f",repeating-linear-gradient(135deg,rgba(243,239,230,.2) 0 4px,transparent 4px 9px) "
        f"{0 if z - a >= 100 else round(a / (100 - (z - a)) * 100, 2)}% 0/{round(z - a, 2)}% 100% no-repeat"
        for a, z in hatch)
    return (f".p-{tok}{{background:linear-gradient(180deg,rgba(255,255,255,.14),rgba(255,255,255,0) 55%){hatched},"
            f"linear-gradient(90deg,{','.join(stops)})}}")


def paint_css(tokens: Iterable[str]) -> str:
    """Rules for recorded tokens. Anything not matching the token grammar is dropped, so the output
    is a pure function of colours and numbers: nothing bridge-supplied can reach the stylesheet."""
    out: list[str] = []
    night: RGB = (8, 9, 14)
    for tok in tokens:
        m = _TOKEN.match(tok)
        if not m:
            continue
        c_hex, g_hex, g_d, a_hex, a_d, p_tok, w_n, l_n = m.groups()
        if c_hex:
            out.append(f".c-{c_hex}{{--g:#{c_hex}}}")
        elif g_hex:
            c = (int(g_hex[0:2], 16), int(g_hex[2:4], 16), int(g_hex[4:6], 16))
            lum = int(g_d) / 9
            a = 0.7 + lum * 0.3
            base = mix(c, night, .88)
            out.append(
                f".g-{g_hex}-{g_d}{{background:radial-gradient(circle at 28% 22%,{_rgba(mix(c, (255, 255, 255), .25), a)} 0,"
                f"{_rgba(c, a * .85)} 18%,{_rgba(mix(c, night, .45), .75)} 34%,rgba(8,9,14,0) 62%),"
                f"radial-gradient(circle at 82% 78%,{_rgba(c, .3 + .3 * lum)} 0,transparent 42%),"
                f"rgb({base[0]},{base[1]},{base[2]})}}")
        elif a_hex:
            out.append(f".a-{a_hex}-{a_d}{{background:#{a_hex};opacity:{round(.18 + int(a_d) / 9 * .25, 3)}}}")
        elif p_tok:
            out.append(_band_rule(p_tok))
        elif w_n:
            out.append(f".w-{int(w_n)}{{width:{int(w_n)}%}}")
        elif l_n:
            out.append(f".l-{int(l_n)}{{left:{int(l_n)}%}}")
    return "\n".join(out) + "\n"


# ------------------------------------------------------------------ helpers

def pct(bri: int) -> int:
    """v1 bri 1..254 -> the percent the UI shows (never 0 for a lit light)."""
    return max(1, math.floor(bri / 254 * 100 + 0.5))


def ago(ts: object, now: float | None = None) -> str:
    """Bridge `lastupdated` (UTC, no zone) -> '12 min ago'."""
    if not isinstance(ts, str) or not ts or ts == "none":
        return "never"
    try:
        t = datetime.fromisoformat(ts).replace(tzinfo=UTC).timestamp()
    except ValueError:
        return ts
    m = round(((time.time() if now is None else now) - t) / 60)
    if m < 1:
        return "just now"
    if m < 60:
        return f"{m} min ago"
    h = round(m / 60)
    if h < 48:
        return f"{h} h ago"
    d = round(h / 24)
    return f"{d} d ago" if d < 60 else f"{round(d / 30)} mo ago"


def _int(v: object) -> int | None:
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def slug_for(name: str, bridge_id: str) -> str:
    first = name.split()[0].lower() if name.strip() else ""
    return re.sub(r"[^a-z0-9-]", "", first) or bridge_id.lower()


def ct_knob(ct: int, ct_min: int, ct_max: int) -> int:
    """THE white-bar mapping: `(ct_max - ct) / (ct_max - ct_min) * 100`, clamped 0..100.
    The bar is warm (high mired) on the left; app.js `ctPos` is the same formula."""
    if ct_max <= ct_min:
        return 0
    return max(0, min(100, round((ct_max - ct) / (ct_max - ct_min) * 100)))


def ct_slider(ct: int, ct_min: int, ct_max: int) -> int:
    """Range-input value for `ct` on a min=ct_min max=ct_max input: `ct_min + ct_max - ct` (clamped),
    so the native thumb lands where `ct_knob` puts the knob; the handler sends `ct_min + ct_max - v`."""
    return ct_min + ct_max - max(ct_min, min(ct_max, ct))


# what each v1 power-on mode does, in words (a plug has no colour to come back to)
_POWER_ON_WORDS = {
    "safety": ("On, at the default bright white", "On"),
    "powerfail": ("As it was before the power went off", "As it was before the power went off"),
    "lastonstate": ("On, with the last colour and brightness it had", "On, as it was last switched on"),
    "custom": ("On, at its own custom setting", "On, at its own custom setting"),
}


def power_on_words(mode: str | None, plug: bool = False) -> str:
    """The words for a power-on mode; an unknown mode shows as the bridge names it, none as `—`."""
    if not mode:
        return "—"
    words = _POWER_ON_WORDS.get(mode)
    return mode if words is None else words[1 if plug else 0]


# ------------------------------------------------------------------ model objects

@dataclass
class Light:
    bid: str
    id: str
    name: str
    product: str
    type: str
    on: bool
    bri: int
    reachable: bool
    plug: bool
    state: Mapping[str, Any]
    rgb: RGB
    body: Mapping[str, Any]
    rooms: list[Group] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.bid}/{self.id}"

    @property
    def pct(self) -> int:
        return pct(self.bri)

    @property
    def colour_words(self) -> str:
        return describe([self.state])

    @property
    def colormode(self) -> str:
        return str(self.state.get("colormode") or "")

    @property
    def hue_mode(self) -> bool:
        return self.colormode == "xy" and not is_whiteish(self.rgb)

    @property
    def ct(self) -> int | None:
        return _int(self.state.get("ct"))

    @property
    def kelvin(self) -> int | None:
        return kelvin(self.ct) if self.ct else None

    @property
    def ct_pos(self) -> int:
        """Knob position on the white bar (warm left, cool right) over this light's own caps."""
        return ct_knob(self.ct or 370, self.ct_min, self.ct_max)

    @property
    def ct_slider(self) -> int:
        """The `<input type=range>` value for this light's ct: mirrored so the thumb sits on the knob."""
        return ct_slider(self.ct or 370, self.ct_min, self.ct_max)

    @property
    def startup_mode(self) -> str | None:
        """The power-on mode the light reports (`config.startup.mode`); None when it reports no power-on setting."""
        st = (self.body.get("config") or {}).get("startup")
        mode = st.get("mode") if isinstance(st, Mapping) else None
        return mode if isinstance(mode, str) and mode else None

    @property
    def power_on_modes(self) -> list[tuple[str, str]]:
        """(mode, words) the light can be set to: none when it reports no power-on setting; `custom` only when it
        reports saved custom settings (whatever the active mode), since Hue Bridge UI offers no editor for them."""
        if self.startup_mode is None:
            return []
        st = (self.body.get("config") or {}).get("startup") or {}
        modes = ["safety", "powerfail", "lastonstate"]
        if isinstance(st.get("customsettings"), Mapping):
            modes.append("custom")
        return [(m, power_on_words(m, self.plug)) for m in modes]

    @property
    def power_on(self) -> str:
        """The current power-on mode, in words."""
        return power_on_words(self.startup_mode, self.plug)

    @property
    def caps(self) -> Mapping[str, Any]:
        c = (self.body.get("capabilities") or {}).get("control")
        return c if isinstance(c, Mapping) else {}

    @property
    def has_colour(self) -> bool:
        return not self.plug and ("colorgamut" in self.caps or "xy" in self.state)

    @property
    def streamable(self) -> bool:
        """v1 `capabilities.streaming.renderer`: only these can run a host-streamed effect."""
        s = (self.body.get("capabilities") or {}).get("streaming")
        return not self.plug and isinstance(s, Mapping) and s.get("renderer") is True

    @property
    def has_ct(self) -> bool:
        return not self.plug and ("ct" in self.caps or "ct" in self.state)

    @property
    def ct_min(self) -> int:
        ct = self.caps.get("ct")
        return _int(ct.get("min")) or 153 if isinstance(ct, Mapping) else 153

    @property
    def ct_max(self) -> int:
        ct = self.caps.get("ct")
        return _int(ct.get("max")) or 500 if isinstance(ct, Mapping) else 500

    @property
    def ls_token(self) -> str:
        """`<bid>/<id>:<on 0|1>:<bri>:<rgb hex>`, the client's starting copy of this light;
        the browser re-lights from `/api/events` frames of the same shape."""
        return f"{self.bid}/{self.id}:{1 if self.on else 0}:{self.bri}:{_hex(self.rgb)}"

    @property
    def draft(self) -> dict[str, Any]:
        """The scene editor's starting point for this light (JSON in a data attribute)."""
        xy = self.state.get("xy")
        return {"id": self.id, "name": self.name, "on": self.on, "bri": self.bri, "plug": self.plug,
                "ct": self.ct, "xy": list(xy) if isinstance(xy, list) else None,
                "mode": "xy" if self.colormode == "xy" else "ct", "col": self.has_colour, "ctc": self.has_ct,
                "ctmin": self.ct_min, "ctmax": self.ct_max}

    @property
    def hue_pos(self) -> int:
        r, g, b = self.rgb
        mx, mn = max(self.rgb), min(self.rgb)
        if mx == mn:
            return 11
        if mx == r:
            h = (60 * ((g - b) / (mx - mn)) + 360) % 360
        elif mx == g:
            h = 60 * ((b - r) / (mx - mn)) + 120
        else:
            h = 60 * ((r - g) / (mx - mn)) + 240
        return max(0, min(100, round(h / 360 * 100)))


@dataclass(frozen=True)
class Band:
    """One distinct colour a scene stores: `n` of its lights at that colour, `lum` their mean `bri / 254`
    (0 for lights the scene turns off, painted Matte). `keep`: the scene turns these colour lights on without
    storing a colour, so they keep whatever colour they have (painted as a neutral hatch, never a guess)."""

    rgb: RGB
    lum: float
    n: int
    keep: bool = False

    @property
    def on(self) -> bool:
        return self.lum > 0


# Show every colour a scene stores. The largest live scenes store 16 (Rainbow Mix-Animation and
# Rainbow Mix on 16 lights); past 16 bands the strip keeps the 16 most common and the card says "+N colours".
_MAX_BANDS = 16
# iConnectHue stores an animation as same-name "<name>-Animation" scenes, one per step, appdata `<8 hex>_<...>`; the
# 8-hex prefix names the step (the same prefixes in every room), and its rule chain `XFDani[<group>][<lane>]...`
# recalls step N's scene on the group when the step sensor reads N.
_ANIM_DATA = re.compile(r"^([0-9A-F]{8})_")
_ANIM_RULE = re.compile(r"^XFDani\[(\d+)\]\[\d+\]")
_GROUP_ACTION = re.compile(r"^/groups/(\d+)/action$")


def _near(a: Band, b: Band) -> bool:
    """Two bands paint the same colour (a palette entry restating a light's colour, xy rounding apart)."""
    if a.keep or b.keep:
        return a.keep and b.keep
    return a.on == b.on and max(abs(x - y) for x, y in zip(a.rgb, b.rgb, strict=True)) <= 8


# the bridge's `prism` effect walks the whole colour wheel: its strip is that wheel (8 hues), never a stored colour
_PRISM = [Band(xy_to_rgb(*hue_to_xy(h)), 1.0, 1) for h in range(0, 360, 45)]


def _palette_band(e: Mapping[str, Any]) -> Band | None:
    bri = _int(e.get("bri"))
    lum = (bri if bri is not None else 254) / 254
    xy, ct = e.get("xy"), _int(e.get("ct"))
    if isinstance(xy, (list, tuple)) and len(xy) == 2:
        return Band(light_rgb({"xy": list(xy)}), lum, 1)
    if ct is not None:
        return Band(light_rgb({"ct": ct}), lum, 1)
    return Band(MATTE, lum, 1, keep=True) if bri is not None else None


def _keeps(st: Mapping[str, Any], lt: Light) -> bool:
    """On, with no colour stored, on a light that has one (a plug or on/off light has none to keep)."""
    return (st.get("on") is not False and "xy" not in st and _int(st.get("ct")) is None
            and (lt.has_colour or lt.has_ct))


def _described(st: Mapping[str, Any]) -> Mapping[str, Any]:
    """A stored light-state as `describe` reads a light's state: scenes store `ct` or `xy` with no `colormode`."""
    if "colormode" in st:
        return st
    return {**st, "colormode": "xy" if "xy" in st else "ct" if _int(st.get("ct")) is not None else ""}


def _mean_pct(states: Sequence[Mapping[str, Any]]) -> int:
    lit = [s for s in states if s.get("on") is not False]
    return pct(round(sum(_int(s.get("bri")) or 254 for s in lit) / len(lit))) if lit else 0


def _state_matches(stored: Mapping[str, Any], lt: Light) -> bool:
    """Does the light show what the scene stores for it right now (cache state, no bridge read)? Only the
    attributes the scene stores are compared; a scene light that cannot be compared is not a match."""
    if not lt.reachable or not isinstance(stored.get("on"), bool):
        return False
    if stored["on"] != lt.on:
        return False
    if not lt.on:
        return True
    if "effect" in stored and stored["effect"] != lt.state.get("effect"):  # a live effect not reported: no match
        return False
    bri = _int(stored.get("bri"))
    if bri is not None and abs(bri - lt.bri) > 3:
        return False
    ct, xy = _int(stored.get("ct")), stored.get("xy")
    if ct is not None:
        return lt.colormode == "ct" and lt.ct is not None and abs(ct - lt.ct) <= 3
    if isinstance(xy, (list, tuple)) and len(xy) == 2:
        now = lt.state.get("xy")
        return (lt.colormode in ("xy", "hs") and isinstance(now, (list, tuple)) and len(now) == 2
                and math.dist((float(xy[0]), float(xy[1])), (float(now[0]), float(now[1]))) <= 0.01)
    return True


@dataclass
class Scene:
    bid: str
    id: str
    name: str
    type: str
    group: Group | None
    lights: list[Light]
    owner: str
    locked: bool
    slug: str = ""
    body: Mapping[str, Any] = field(default_factory=dict)
    # where the scene lives in the UI: its GroupScene group, or (for a LightScene Hue Bridge UI made,
    # tagged) the smallest room/zone holding all its lights. Recall goes through this group.
    home: Group | None = None
    # the light-states the scene stores (`GET /scenes/<id>`, cached by the poll thread), per light id; None = not
    # read yet, or the bridge returned none. Never the lights' current state.
    stored: Mapping[str, Mapping[str, Any]] | None = None
    # the CLIP v2 `palette` entries (`hue_bridge_ui.bridge.scenestates.palette_of`), cached by the poll thread; None = none
    # stored, or not read yet
    palette: Sequence[Mapping[str, Any]] | None = None
    # an iConnectHue animation step: its step number from a rule chain in the house (None = not known), and whether
    # a chain on this bridge recalls this scene
    step: int | None = None
    chain: bool = False
    # the scene FAMILY's colours (`family_bands`) when they hold more than this copy stores; None = paint its own
    family: list[Band] | None = None
    # `_all_bands` computed once: keyed on the objects it reads, so a reassigned `stored` / `palette` / `lights`
    # (or a copy made with other ones) recomputes
    bands_memo: tuple[tuple[int, ...], list[Band] | None] | None = field(default=None, repr=False, compare=False)

    @property
    def family_key(self) -> tuple[str, str] | None:
        """(name, 8-hex appdata prefix) of an iConnectHue scene: every room's copy of one scene carries the same
        prefix on all four bridges (Dusk Glow `0A1B2C3D_AB5<room>...`). None for an animation step or a scene
        without that prefix (Hue app, Hue Bridge UI)."""
        data = (self.body.get("appdata") or {}).get("data") if isinstance(self.body.get("appdata"), Mapping) else None
        m = _ANIM_DATA.match(data) if isinstance(data, str) and self.anim_key is None else None
        return (self.name, m.group(1)) if m else None

    @property
    def anim_key(self) -> str | None:
        """The step prefix when this scene is one step of an iConnectHue animation, else None."""
        data = (self.body.get("appdata") or {}).get("data") if isinstance(self.body.get("appdata"), Mapping) else None
        m = _ANIM_DATA.match(data) if isinstance(data, str) and self.name.endswith("-Animation") else None
        return m.group(1) if m else None

    @property
    def edit_href(self) -> str:
        return u(f"/scenes/{self.slug}/{self.id}/edit")

    @property
    def tagged(self) -> bool:
        return tag_of(Resource(Class.scenes, self.id, dict(self.body))) is not None

    @property
    def states(self) -> list[Mapping[str, Any]] | None:
        """The stored state of every listed light, in list order; None when any is unknown."""
        if not self.stored or not self.lights:
            return None
        out = [self.stored.get(lt.id) for lt in self.lights]
        return [s for s in out if s is not None] if all(s is not None for s in out) else None

    @property
    def complete(self) -> bool:
        """Every light the scene lists resolved to a known light (a scene light missing from the cache cannot be
        compared, so `now` and the duplicate check do not claim anything about it)."""
        ids = self.body.get("lights")
        return not isinstance(ids, list) or len(ids) == len(self.lights)

    @property
    def keys(self) -> str:
        """`<bid>/<id>` of every scene light (the client clears a stale Now mark when one of them changes)."""
        return " ".join(f"{lt.bid}/{lt.id}" for lt in self.lights)

    def _all_bands(self) -> list[Band] | None:
        """Every colour the scene holds, uncapped: one band per distinct stored light colour (first appearance, as
        wide as its lights), then each palette entry no light band already paints (one light wide). When the palette
        has a colour, lights that store none ("keeps its colour") take the palette's colours and get no hatch band.
        None when neither the light-states nor a palette are known."""
        sts = self.states
        pal = [b for b in (_palette_band(e) for e in self.palette or ()) if b is not None]
        if not any(not p.keep for p in pal) and any(e.get("effect") == "prism" for e in self.palette or ()):
            pal += _PRISM
        if sts is None and not pal:
            return None
        acc: dict[tuple[RGB, bool, bool], list[int]] = {}
        for st, lt in zip(sts or (), self.lights, strict=False):
            on, keep = st.get("on") is not False, _keeps(st, lt)
            rgb = MATTE if not on or keep else light_rgb(st)
            acc.setdefault((rgb, on, keep), []).append((_int(st.get("bri")) or 254) if on else 0)
        bands = [Band(rgb, sum(b) / len(b) / 254, len(b), keep) for (rgb, _, keep), b in acc.items()]
        if any(not p.keep for p in pal):
            bands = [bd for bd in bands if not bd.keep]
        for p in pal:
            if not any(_near(p, bd) for bd in bands):
                bands.append(p)
        return sorted(bands, key=lambda bd: not bd.on)

    def _bands_once(self) -> list[Band] | None:
        """`_all_bands`, computed once per scene object (a house is built per request, so once per request)."""
        key = (id(self.stored), id(self.palette), *map(id, self.lights))
        if self.bands_memo is None or self.bands_memo[0] != key:
            self.bands_memo = (key, self._all_bands())
        return self.bands_memo[1]

    @property
    def bands(self) -> list[Band] | None:
        """`_all_bands`, at most `_MAX_BANDS` (the most common, in their order); `more` counts the rest. None when
        nothing is known: the card says so, it never guesses."""
        bands = self._bands_once()
        if bands is None or len(bands) <= _MAX_BANDS:
            return bands
        top = set(sorted(range(len(bands)), key=lambda i: -bands[i].n)[:_MAX_BANDS])
        return [bd for i, bd in enumerate(bands) if i in top]

    @property
    def more(self) -> int:
        """Colours the strip leaves out past `_MAX_BANDS` (the card prints "+N colours")."""
        bands = self._bands_once()
        return max(0, len(bands) - _MAX_BANDS) if bands else 0

    @property
    def words(self) -> str:
        """What the scene stores, in words ("2700 K warm", "red · violet", "off"); "" when not read."""
        sts = self.states
        if sts is None:
            return ""
        lit = [(s, lt) for s, lt in zip(sts, self.lights, strict=True) if s.get("on") is not False]
        if not lit:
            return "off"
        tinted = [(s, lt) for s, lt in lit if lt.has_colour or lt.has_ct]  # a plug / on-off light has no colour
        col = [s for s, lt in tinted if not _keeps(s, lt)]
        kept = len(tinted) - len(col)
        pal = [({"xy": e["xy"]} if "xy" in e else {"ct": e["ct"]}) for e in self.palette or () if "xy" in e or "ct" in e]
        effects = [str(e["effect"]) for e in self.palette or () if "effect" in e]
        if pal:  # the palette colours the lights that store none (as `_all_bands` paints them)
            col, kept = [*col, *pal], 0
        elif "prism" in effects:
            kept = 0
        words = describe([_described(st) for st in col]) if col else ""
        keep = ("keeps its colour" if kept == 1 else "keep their colours") if kept else ""
        fx = " · ".join(f"{e} effect" for e in effects)
        return " · ".join(w for w in (words, keep, fx) if w) or "on"

    @property
    def now(self) -> bool:
        """The scene's lights show its stored states right now. Claimed only when every light is known and
        matches (`_state_matches`); otherwise not claimed. A v2 palette effect (`prism`) is never reported by the v1
        light cache, and a palette colour on a light that stores none cannot be compared: neither is claimed."""
        sts = self.states
        if sts is None or not self.complete:
            return False
        pal = self.palette or ()
        if any("effect" in e for e in pal):
            return False
        if any("xy" in e or "ct" in e for e in pal) and any(_keeps(st, lt) for st, lt in zip(sts, self.lights,
                                                                                             strict=True)):
            return False
        return all(_state_matches(st, lt) for st, lt in zip(sts, self.lights, strict=True))

    def fingerprint(self) -> str | None:
        """Equal for two scenes that store the same thing for the same lights; None when not read."""
        sts = self.states
        if sts is None or not self.complete:
            return None
        keep = ("on", "bri", "ct", "xy", "effect", "transitiontime")
        return repr((sorted((lt.id, sorted((k, repr(v)) for k, v in st.items() if k in keep))
                            for lt, st in zip(self.lights, sts, strict=True)), repr(self.palette)))


# per-light colours of a family's largest copy closer than this (CIE xy) to the band they join are one band: the
# copy samples one gradient once per light, so neighbours a few thousandths apart are the same swatch
_FAMILY_XY = 0.03


def _xy(st: Mapping[str, Any]) -> tuple[float, float] | None:
    xy = st.get("xy")
    if st.get("on") is False or not isinstance(xy, (list, tuple)) or len(xy) != 2:
        return None
    return float(xy[0]), float(xy[1])


def _gradient_bands(points: Sequence[tuple[float, float]]) -> list[Band]:
    """Colours along their gradient (the line through the two farthest apart, the larger-x end first), each run
    of neighbours within `_FAMILY_XY` of the run's first colour merged into one band at the run's mean."""
    if not points:
        return []
    ends = max(((p, q) for p in points for q in points), key=lambda pq: math.dist(*pq))
    a, z = sorted(ends, key=lambda p: (-p[0], -p[1]))
    ax = (z[0] - a[0], z[1] - a[1])
    runs: list[list[tuple[float, float]]] = []
    for p in sorted(points, key=lambda p: (p[0] - a[0]) * ax[0] + (p[1] - a[1]) * ax[1]):
        if runs and math.dist(p, runs[-1][0]) <= _FAMILY_XY:
            runs[-1].append(p)
        else:
            runs.append([p])
    return [Band(light_rgb({"xy": [sum(p[0] for p in r) / len(r), sum(p[1] for p in r) / len(r)]}), 1.0, 1)
            for r in runs]


def family_bands(members: Sequence[Scene]) -> list[Band] | None:
    """The richest colours one scene family holds (a 3-light room's Dusk Glow shows 3 of the
    scene's 8): the stored v2 palette with the most colours, or the per-light colours of the copy that stores the
    most, merged along the gradient (`_gradient_bands`), whichever has more (the palette on a tie: it is the
    scene's own swatch list). At most `_MAX_BANDS`, lum 1 (the card paints them at the room's own brightness).
    None when no member is read."""
    pals: list[list[Band]] = []
    lights: list[list[Band]] = []
    for sc in sorted(members, key=lambda s: (s.bid, s.id)):
        pal: list[Band] = []
        for b in (_palette_band(e) for e in sc.palette or ()):
            if b is not None and not b.keep and not any(_near(b, x) for x in pal):
                pal.append(Band(b.rgb, 1.0, 1))
        if pal:
            pals.append(pal)
        pts = [p for p in (_xy(st) for st in (sc.states or ())) if p is not None]
        if pts:
            lights.append(_gradient_bands(pts))
    best_pal = max(pals, key=len, default=[])
    best_lights = max(lights, key=len, default=[])
    best = best_pal if len(best_pal) >= len(best_lights) else best_lights
    return best[:_MAX_BANDS] or None


def _apply_families(scenes: Iterable[Scene]) -> None:
    """Give every iConnectHue scene whose family holds more colours than it stores the family's strip, painted at
    the copy's own mean brightness. A copy not read yet, or one that turns every light off, keeps its own strip."""
    fams: dict[tuple[str, str], list[Scene]] = {}
    for sc in scenes:
        if (k := sc.family_key) is not None:
            fams.setdefault(k, []).append(sc)
    for members in fams.values():
        if len(members) < 2:
            continue
        fam = family_bands(members)
        for sc in members:
            own = sc.bands
            lit = [bd for bd in own or () if bd.on and not bd.keep]
            if fam is None or not lit or len(fam) <= len(lit):
                continue
            lum = sum(bd.lum * bd.n for bd in lit) / sum(bd.n for bd in lit)
            sc.family = [Band(bd.rgb, lum, 1) for bd in fam]


@dataclass
class SceneCard:
    """What a scene card / chip shows: one scene standing for `copies` identical same-name scenes in the same
    place, and `cue`, the words that tell it from same-name scenes that differ ("" when there are none)."""

    sc: Scene
    copies: int = 1
    cue: str = ""
    # the chip's cue: `cue`, plus the light count when only the count tells it apart (a chip shows no count)
    chip_cue: str = ""
    # an iConnectHue animation: its step scenes in step order (`sc` is the first); empty for a plain scene
    steps: list[Scene] = field(default_factory=list)

    @property
    def bands(self) -> list[Band] | None:
        """The strip: a plain scene's `bands` (its family's, `Scene.family`, when the family holds more colours);
        an animation's one band per step, in step order, each the colour that
        step stores for the scene's first light (that light's walk through the animation, which is the palette
        iConnectHue shows). None when a step is not read yet."""
        if not self.steps:
            return self.sc.family or self.sc.bands
        out: list[Band] = []
        lt = self.steps[0].lights[0]  # one fixed light across all steps, whatever order a step lists its lights in
        for st in self.steps:
            first = (st.stored or {}).get(lt.id)
            if first is None:
                return None
            on = first.get("on") is not False
            keep = on and _keeps(first, lt)
            out.append(Band(MATTE if not on or keep else light_rgb(first),
                            ((_int(first.get("bri")) or 254) if on else 0) / 254, 1, keep))
        return out[:_MAX_BANDS]

    @property
    def chip_bands(self) -> list[Band] | None:
        """A chip's swatch: the colours tapping it recalls. A chip has no own-colour ticks, so a plain scene's chip
        paints this copy's own `bands`, never the family's; an animation keeps its step strip."""
        return self.bands if self.steps else self.sc.bands

    @property
    def more(self) -> int:
        if self.sc.family and not self.steps:
            return 0
        return max(0, len(self.steps) - _MAX_BANDS) if self.steps else self.sc.more

    @property
    def own(self) -> list[Band] | None:
        """This room's own stored colours when the strip paints the family's (ticks under the strip), else None."""
        return self.sc.bands if self.sc.family and not self.steps else None

    @property
    def title(self) -> str:
        """The name as the card prints it: a word joiner after each hyphen, so "Rainbow Mix-Animation" wraps at its
        space ("Rainbow" / "Mix-Animation"), never after the hyphen (a hyphen is a line-break opportunity; a word
        longer than the card still breaks anywhere through `overflow-wrap`)."""
        return self.sc.name.replace("-", "-\u2060")

    @property
    def first_step(self) -> str:
        """What tapping the animation card recalls, in words: "step N" when a chain numbers the first step, else
        "one step" (the order is then the prefixes', not the animation's)."""
        n = self.steps[0].step if self.steps else None
        return f"step {n}" if n is not None else "one step"

    @property
    def step_cards(self) -> list[SceneCard]:
        """One chip per step (each recalls that step alone), cued by its step number, or its place when the house
        holds no chain that numbers it."""
        return [SceneCard(st, chip_cue=f"step {st.step}" if st.step is not None else f"part {i + 1}")
                for i, st in enumerate(self.steps)]

    @property
    def cue_line(self) -> str:
        """`cue` as the card prints it: each "·" glued to the word before it (no-break space), so a wrapped line
        never starts with a dangling "·"."""
        return self.cue.replace(" · ", "\u00a0· ")


def _saved(sc: Scene) -> str:
    ts = sc.body.get("lastupdated")
    try:
        d = datetime.fromisoformat(str(ts))
    except ValueError:
        return ""
    return f"saved {d.day} {d:%b %Y}"


def scene_cards(scenes: Sequence[Scene], limit: int | None = None) -> list[SceneCard]:
    """Cards in the given order. Same-name scenes in one place (home group, or loose) that store the same thing
    collapse to one card (`copies`); the ones that differ get a cue naming what differs: the colours, else the
    brightness, else the light count, else when each was saved, and only then a plain number. Nothing on the
    bridge changes; this is presentation. The steps of an iConnectHue animation (same name, same lights, one
    distinct step prefix each, at least two) are one card standing for all of them, in step order.
    `limit`: only the first `limit` cards are shown (Home's chips): the list is still complete, but cues are
    worked out only for clusters with a card among those."""
    clusters: dict[tuple[str | None, str], list[Scene]] = {}
    for sc in scenes:
        clusters.setdefault((sc.home.key if sc.home else None, sc.name), []).append(sc)
    cards: dict[str, SceneCard] = {}
    for key, same in list(clusters.items()):
        anims: dict[frozenset[str], list[Scene]] = {}
        for sc in same:  # the light SET: two steps may list the same lights in another order
            if sc.anim_key is not None:
                anims.setdefault(frozenset(lt.id for lt in sc.lights), []).append(sc)
        for steps in anims.values():
            if len(steps) < 2 or len({sc.anim_key for sc in steps}) != len(steps):
                continue  # one scene, or two copies of a step: not a step set
            steps.sort(key=lambda sc: (sc.step is None, sc.step or 0, sc.anim_key or "", sc.id))
            cards[steps[0].id] = SceneCard(steps[0], steps=steps)
            ids = {sc.id for sc in steps}
            same = [sc for sc in same if sc.id not in ids]
        clusters[key] = same
    cue_sets: list[list[SceneCard]] = []
    for same in clusters.values():
        groups: dict[str, list[Scene]] = {}
        for sc in same:
            fp = sc.fingerprint()
            groups.setdefault(fp if fp is not None else "?" + sc.id, []).append(sc)
        kept = [SceneCard(min(g, key=lambda s: (not s.tagged, s.id)), copies=len(g)) for g in groups.values()]
        if len(kept) > 1:
            cue_sets.append(kept)
        for c in kept:
            cards[c.sc.id] = c
    out = [cards[sc.id] for sc in scenes if sc.id in cards]
    shown = {id(c) for c in (out if limit is None else out[:limit])}
    for kept in cue_sets:
        if any(id(c) in shown for c in kept):
            _cue(kept)
    return out


def _look(bands: Sequence[Band] | None) -> str:
    """What a strip looks like: its bands with widths as proportions (1 light at red reads as 2 lights at red), and a
    keep-colour band without its brightness (`_band_rule` paints every keep band the same hatch)."""
    if bands is None:
        return "?"
    g = math.gcd(*(min(9, bd.n) for bd in bands[:_MAX_BANDS]))
    return band_token([Band(bd.rgb, 1.0 if bd.keep else bd.lum, min(9, bd.n) // g, bd.keep)
                       for bd in bands[:_MAX_BANDS]])


def _cue(kept: Sequence[SceneCard]) -> None:
    """Set `cue` on same-name cards that store different things. The strip tells them apart, so a card whose strip
    no other card in the cluster paints gets no cue: no colour words (the colours are shown
    graphically). Cards that look the same (same strip, or not read yet) and have the same light count get when
    each was saved, and a plain "version N" / "copy N" only when that does not tell them apart either; never an id.
    A chip shows no light count, so its `chip_cue` adds the count when only the count tells two chips apart."""
    known = all(c.sc.states is not None for c in kept)
    looks: dict[str, list[int]] = {}
    for i, c in enumerate(kept):
        looks.setdefault(_look(c.sc.bands), []).append(i)
    parts: list[list[str]] = [[] for _ in kept]
    chip: list[list[str]] = [[] for _ in kept]
    for idx in looks.values():
        if len(idx) < 2:
            continue

        def distinct() -> bool:
            return len({(len(kept[i].sc.lights), *parts[i]) for i in idx}) == len(idx)

        saved = [_saved(kept[i].sc) for i in idx]
        if not distinct() and len(set(saved)) > 1:
            for i, v in zip(idx, saved, strict=True):
                if v:
                    parts[i].append(v)
        if not distinct():  # unread copies are not claimed to differ: "copy N", never "version"
            for k, i in enumerate(idx):
                parts[i].append(f"{'version' if known else 'copy'} {k + 1}")
        by_words = len({tuple(parts[i]) for i in idx}) == len(idx)
        for i in idx:
            n = len(kept[i].sc.lights)
            chip[i] = parts[i] if by_words else [*parts[i], f"{n} light{'' if n == 1 else 's'}"]
    for c, p, cp in zip(kept, parts, chip, strict=True):
        c.cue, c.chip_cue = " · ".join(p), " · ".join(cp)


@dataclass
class Group:
    bid: str
    id: str
    name: str
    type: str  # Room | Zone
    klass: str
    lights: list[Light]
    bridge: Bridge
    scenes: list[Scene] = field(default_factory=list)

    @property
    def key(self) -> str:
        return f"{self.bid}/{self.id}"

    @property
    def href(self) -> str:
        return u(f"/room/{self.bridge.slug}/{self.id}")

    @property
    def lit(self) -> list[Light]:
        return [lt for lt in self.lights if lt.on]

    @property
    def colour(self) -> GroupColour:
        return group_colour(lt.state for lt in self.lights)

    @property
    def bri(self) -> int:
        lit = self.lit
        return round(sum(lt.bri for lt in lit) / len(lit)) if lit else 254

    @property
    def pct(self) -> int:
        return pct(self.bri)

    @property
    def colour_words(self) -> str:
        return describe([lt.state for lt in self.lit])

    @property
    def ls_attr(self) -> str:
        return " ".join(lt.ls_token for lt in self.lights)


@dataclass
class Device:
    """One PHYSICAL accessory: its bridge entries folded together (motion = presence + light level
    + temperature; tap dial = switch + rotary)."""

    bid: str
    id: str  # the primary entry (switch / presence)
    kind: str
    name: str
    product: str
    model: str
    entries: list[tuple[str, Mapping[str, Any]]]
    bridge: Bridge
    room: Group | None = None
    room_by_name: bool = True  # False when the room came from the device's enabled rules

    @property
    def primary(self) -> Mapping[str, Any]:
        return self.entries[0][1]

    @property
    def battery(self) -> int | None:
        return _int((self.primary.get("config") or {}).get("battery"))

    @property
    def reachable(self) -> bool:
        return bool((self.primary.get("config") or {}).get("reachable", True))

    @property
    def lastupdated(self) -> str:
        stamps = [str((b.get("state") or {}).get("lastupdated") or "none") for _, b in self.entries]
        real = sorted(s for s in stamps if s != "none")
        return real[-1] if real else "none"

    @property
    def last_press(self) -> str:
        return str((self.primary.get("state") or {}).get("lastupdated") or "none")

    @property
    def outdoor(self) -> bool:
        return self.model == "SML004"

    def _companion(self, typ: str) -> Mapping[str, Any] | None:
        return next((b for _, b in self.entries if b.get("type") == typ), None)

    @property
    def presence(self) -> bool | None:
        v = (self.primary.get("state") or {}).get("presence")
        return v if isinstance(v, bool) else None

    @property
    def lux(self) -> int | None:
        c = self._companion("ZLLLightLevel")
        ll = _int((c.get("state") or {}).get("lightlevel")) if c else None
        return None if ll is None else round(10 ** ((ll - 1) / 10000))

    @property
    def temp_c(self) -> float | None:
        c = self._companion("ZLLTemperature")
        t = _int((c.get("state") or {}).get("temperature")) if c else None
        return None if t is None else round(t / 100, 1)

    @property
    def devicemode(self) -> str:
        return str((self.primary.get("config") or {}).get("devicemode") or "")

    @property
    def inputs(self) -> int:
        """Inputs the module reports: its configured devicemode wins (an RDM004 set to `singlerocker`
        reports one input); the model is the fallback when the bridge gives no mode."""
        mode = self.devicemode
        if mode.startswith("single"):
            return 1
        if mode.startswith("dual"):
            return 2
        return 2 if self.model == "RDM004" else 1

    @property
    def href(self) -> str:
        return u(f"/devices/{self.bridge.slug}/{self.kind}/{self.id}")

    @property
    def program_href(self) -> str:
        return u(f"/program/{self.bridge.slug}/{self.id}")


@dataclass
class Bridge:
    id: str
    name: str
    slug: str
    ip: str
    apiversion: str
    reachable: bool
    capabilities: Mapping[str, Any] | None
    meta: Mapping[str, Any]
    lights: list[Light] = field(default_factory=list)
    groups: list[Group] = field(default_factory=list)
    scenes: list[Scene] = field(default_factory=list)
    devices: list[Device] = field(default_factory=list)
    n_sensors: int = 0
    n_rules: int = 0
    rule_owners: dict[str, int] = field(default_factory=dict)  # iConnectHue / other app / Hue Bridge UI

    @property
    def cue(self) -> str:
        """The quiet lowercase bridge cue on tiles (DESIGN.md: `· yard`): the bridge's slug."""
        return self.slug

    @property
    def scene_slots(self) -> int | None:
        """Scenes Hue Bridge UI may still create here (the `/capacity` "usable by Hue Bridge UI"); None = not read."""
        return next(r.usable for r in capacity_rows(self.capabilities) if r.cls == "scenes")

    def cap(self, cls: str) -> tuple[int | None, int | None]:
        e = (self.capabilities or {}).get(cls)
        if not isinstance(e, Mapping):
            return None, None
        return _int(e.get("total")), _int(e.get("available"))

    @property
    def rules_bar(self) -> str:
        """Class of this bridge's bar in the capacity pill: semantic colour + height step."""
        total, avail = self.cap("rules")
        if not total or avail is None:
            return "unk h0"
        p = (total - avail) / total
        tone = "bad" if p > 0.94 else "warn" if p > 0.8 else "ok"
        return f"{tone} h{max(1, math.ceil(p * 4))}"

    def used(self, cls: str) -> int | None:
        total, avail = self.cap(cls)
        return None if total is None or avail is None else total - avail


@dataclass
class House:
    bridges: list[Bridge]

    @property
    def lights(self) -> list[Light]:
        return [lt for b in self.bridges for lt in b.lights]

    @property
    def groups(self) -> list[Group]:
        return sorted((g for b in self.bridges for g in b.groups), key=lambda g: g.name.lower())

    @property
    def scenes(self) -> list[Scene]:
        return [s for b in self.bridges for s in b.scenes]

    @property
    def devices(self) -> list[Device]:
        return [d for b in self.bridges for d in b.devices]

    def bridge(self, ref: str) -> Bridge | None:
        r = ref.lower()
        return next((b for b in self.bridges if b.slug == r or b.id.lower() == r), None)

    def group(self, bref: str, gid: str) -> Group | None:
        b = self.bridge(bref)
        return next((g for g in b.groups if g.id == gid), None) if b else None

    def counts(self) -> dict[str, int]:
        ls = self.lights
        out = {"lights": sum(1 for lt in ls if not lt.plug), "plugs": sum(1 for lt in ls if lt.plug)}
        for k in KINDS:
            out[k] = sum(1 for d in self.devices if d.kind == k)
        out["motion_indoor"] = sum(1 for d in self.devices if d.kind == "motion" and not d.outdoor)
        out["motion_outdoor"] = sum(1 for d in self.devices if d.kind == "motion" and d.outdoor)
        return out

    def rules_used(self) -> tuple[int, int] | None:
        """(used, total) rules across the bridges whose capabilities were read; None if none were."""
        used = total = 0
        seen = False
        for b in self.bridges:
            t, a = b.cap("rules")
            if t is not None and a is not None:
                used, total, seen = used + t - a, total + t, True
        return (used, total) if seen else None


# ------------------------------------------------------------------ scene creator drafts

_PICK_PALETTE = ("Ember", "Gold", "Rose")      # the reference's starting palette (indices 5, 6, 11)
_PICK_GRADIENT = ("Gold", "Rose", "Violet")    # the reference's starting gradient stops


def _hue_of(c: RGB) -> int:
    r, g, b = c
    mx, mn = max(c), min(c)
    if mx == mn:
        return 40
    if mx == r:
        h = (60 * ((g - b) / (mx - mn)) + 360) % 360
    elif mx == g:
        h = 60 * ((b - r) / (mx - mn)) + 120
    else:
        h = 60 * ((r - g) / (mx - mn)) + 240
    return round(h) % 360


def _draft_state(d: dict[str, Any], st: Mapping[str, Any]) -> None:
    if isinstance(st.get("on"), bool):
        d["on"] = st["on"]
    if _int(st.get("bri")):
        d["bri"] = _int(st.get("bri"))
    xy = st.get("xy")
    if isinstance(xy, (list, tuple)) and len(xy) == 2 and d["col"]:
        d["xy"], d["mode"] = [float(xy[0]), float(xy[1])], "xy"
    elif _int(st.get("ct")) and d["ctc"]:
        d["ct"], d["mode"] = _int(st.get("ct")), "ct"


def _apply_pal(d: dict[str, Any], p: tuple[str, int | None, tuple[float, float] | None, RGB]) -> None:
    if d["plug"]:
        return
    if p[1] is not None and d["ctc"]:
        d["ct"], d["mode"] = p[1], "ct"
    elif p[2] is not None and d["col"]:
        d["xy"], d["mode"] = list(p[2]), "xy"
    d["on"] = True


def _finish(d: dict[str, Any]) -> dict[str, Any]:
    st = {"on": d["on"], "bri": d["bri"], "colormode": d["mode"]}
    if d["mode"] == "xy" and d["xy"]:
        st["xy"] = d["xy"]
    elif d["ct"]:
        st["ct"] = d["ct"]
    d["rgb"] = light_rgb(st)
    d["hex"] = _hex(d["rgb"])
    d["hue"] = _hue_of(d["rgb"])
    d["ctr"] = ct_slider(d["ct"] or 370, d["ctmin"], d["ctmax"])
    if not d["on"]:
        d["desc"] = "off"
    elif d["plug"]:
        d["desc"] = "on"
    else:
        d["desc"] = f"{pct(d['bri'])}% · {describe([st])}"
    return d


def scene_drafts(lights: Sequence[Light], mode: str,
                 stored: Mapping[str, Any] | None = None) -> tuple[list[dict[str, Any]], list[str]]:
    """The scene editor's per-light drafts and the picked palette names. `current`: the lights as
    they are now; `palette`: Ember/Gold/Rose dealt round-robin; `gradient`: Gold -> Rose -> Violet,
    light i of n sampling the strip at i/(n-1) (nearest stop's colour); `stored` (an existing scene's
    lightstates, read from the bridge) overrides `current`. The browser re-deals on every change and
    builds the lightstates it saves from these same drafts."""
    by = {p[0]: p for p in PALETTE}
    out = [dict(lt.draft) for lt in lights]
    picked: list[str] = []
    for d in out:
        if stored is not None and isinstance(stored.get(d["id"]), Mapping):
            _draft_state(d, stored[d["id"]])
    if mode == "palette":
        picked = list(_PICK_PALETTE)
        for i, d in enumerate(out):
            _apply_pal(d, by[picked[i % len(picked)]])
    elif mode == "gradient":
        picked = list(_PICK_GRADIENT)
        n = len(out)
        for i, d in enumerate(out):
            t = 0.0 if n == 1 else i / (n - 1)
            _apply_pal(d, by[picked[min(len(picked) - 1, round(t * (len(picked) - 1)))]])
    return [_finish(d) for d in out], picked


# ------------------------------------------------------------------ physical-device collapsing

def _mac(body: Mapping[str, Any]) -> str:
    uid = str(body.get("uniqueid") or "")
    return uid.split("-", 1)[0] if uid else ""


def collapse_devices(sensors: Sequence[tuple[str, Mapping[str, Any]]]) -> list[tuple[str, list[tuple[str, Mapping[str, Any]]]]]:
    """Fold a bridge's v1 sensors into physical accessories: [(kind, entries)], primary entry first.

    Companion entries are matched by the device MAC in `uniqueid` (the part before the first `-`),
    falling back to model + adjacent id (motion) or model + name (tap dial) when `uniqueid` is absent.
    CLIP/virtual sensors and Daylight are not physical devices and are skipped.
    """
    entries = sorted(((sid, b) for sid, b in sensors), key=lambda kv: (len(kv[0]), kv[0]))
    used: set[str] = set()
    out: list[tuple[str, list[tuple[str, Mapping[str, Any]]]]] = []

    def num(sid: str) -> int:
        return int(sid) if sid.isdigit() else -1

    for sid, s in entries:
        if sid in used:
            continue
        typ, model, mac = s.get("type"), str(s.get("modelid") or ""), _mac(s)
        if typ == "ZLLPresence":
            comp = [(i, b) for i, b in entries if i not in used and i != sid and b.get("type") in _COMPANIONS
                    and ((mac and _mac(b) == mac) or (not mac and b.get("modelid") == model
                                                     and 0 < num(i) - num(sid) <= 2))]
            used.add(sid)
            used.update(i for i, _ in comp)
            out.append(("motion", [(sid, s), *comp]))
        elif model in _DIALS and typ in ("ZLLSwitch", "ZLLRelativeRotary"):
            twins = [(i, b) for i, b in entries if i not in used and i != sid and b.get("modelid") == model
                     and ((mac and _mac(b) == mac) or (not mac and b.get("name") == s.get("name")))]
            group = [(sid, s), *twins]
            used.update(i for i, _ in group)
            group.sort(key=lambda kv: kv[1].get("type") != "ZLLSwitch")  # the switch entry is primary
            out.append(("dial", group))
        elif typ == "ZLLSwitch" and model in _DIMMERS:
            used.add(sid)
            out.append(("dimmer", [(sid, s)]))
        elif typ == "ZLLSwitch" and model in _WALLS:
            used.add(sid)
            out.append(("wall", [(sid, s)]))
    return out


def _name_score(name: str, g: Group) -> int:
    words = [w for w in name.lower().split() if w not in _STOP]
    gw = re.split(r"[\s&]+", g.name.lower())
    return sum(1 for w in words if w in gw)


def _guess_room(name: str, groups: Iterable[Group]) -> Group | None:
    best, score = None, 0
    for g in groups:
        n = _name_score(name, g)
        if n > score:
            best, score = g, n
    return best


_GROUP_ACTION = re.compile(r"^/groups/([^/]+)/action$")


RulesBySensor = Mapping[str, Sequence[tuple[str, Mapping[str, Any]]]]


def rules_by_sensor(rules: Sequence[tuple[str, Mapping[str, Any]]]) -> dict[str, list[tuple[str, Mapping[str, Any]]]]:
    """Every ENABLED rule under each sensor id one of its conditions addresses (`/sensors/<id>/...`), in rule
    order: `room_from_rules` reads a device's rules from this instead of walking every rule per device."""
    out: dict[str, list[tuple[str, Mapping[str, Any]]]] = {}
    for rid, body in rules:
        if body.get("status") != "enabled":
            continue
        seen: set[str] = set()
        for c in body.get("conditions") or []:
            a = str(c.get("address", "")) if isinstance(c, Mapping) else ""
            sid, slash, _ = a.removeprefix("/sensors/").partition("/")
            if a.startswith("/sensors/") and slash and sid not in seen:
                seen.add(sid)
                out.setdefault(sid, []).append((rid, body))
    return out


def room_from_rules(name: str, sensor_ids: Iterable[str], rules: Sequence[tuple[str, Mapping[str, Any]]],
                    groups: Sequence[Group], by_sensor: RulesBySensor | None = None) -> tuple[Group | None, bool]:
    """Spec: (room, by_name). The `Room`-type group most often targeted (`groups/N/action`) by the device's
    ENABLED rules; zones and group 0 count toward no room. A tie goes to the tied room sharing the most name
    words with the device; still tied, or no room target, falls back to today's name guess (by_name=True).
    `by_sensor`: `rules_by_sensor(rules)`, built once per bridge; then only the device's own rules are read."""
    rooms = {g.id: g for g in groups if g.type == "Room"}
    sensor_ids = list(sensor_ids)
    want = tuple(f"/sensors/{s}/" for s in sensor_ids)
    if by_sensor is not None:  # each rule once, even when it names two of the device's sensors
        rules = list({rid: (rid, body) for s in sensor_ids for rid, body in by_sensor.get(s, ())}.values())
    hits: dict[str, int] = {}
    for _, body in rules:
        if body.get("status") != "enabled":
            continue
        conds = body.get("conditions") or []
        if not any(isinstance(c, Mapping) and str(c.get("address", "")).startswith(want) for c in conds):
            continue
        for a in body.get("actions") or []:
            m = _GROUP_ACTION.match(str(a.get("address", ""))) if isinstance(a, Mapping) else None
            if m and m.group(1) in rooms:
                hits[m.group(1)] = hits.get(m.group(1), 0) + 1
    if hits:
        top = max(hits.values())
        tied = [rooms[g] for g, n in hits.items() if n == top]
        if len(tied) == 1:
            return tied[0], False
        scores = [_name_score(name, g) for g in tied]
        if max(scores) > 0 and scores.count(max(scores)) == 1:
            return tied[scores.index(max(scores))], False
    # today's name guess; on an equal score a Room wins over a Zone (`room` is a Room-type group)
    return _guess_room(name, sorted(groups, key=lambda g: g.type != "Room")), True


def owner_class(name: str, token: str, ours: frozenset[str]) -> str:
    if token in ours or is_ours(name, "web"):
        return "Hue Bridge UI"
    return "iConnectHue" if name.lower().startswith("iconnecthue") else "other app"



# ------------------------------------------------------------------ build

def _palette_row(row: Mapping[str, Any] | None, listing: Mapping[str, Any]) -> list[Mapping[str, Any]] | None:
    """A palette row's entries, when the row was read at the listing's stamp (else unread: None)."""
    if not row or row.get("stamp") != scene_stamp(listing):
        return None
    pal = row.get("palette")
    return ([e for e in pal if isinstance(e, Mapping)] or None) if isinstance(pal, list) else None


def anim_steps(rules: Iterable[Mapping[str, Any]],
               scenes: Mapping[str, Mapping[str, Any]]) -> tuple[dict[str, int], dict[str, str]]:
    """iConnectHue's animation rule chains on one bridge (`XFDani[<group>][<lane>]...`): each step rule fires when its
    step sensor (the one it also watches with `dx`) reads N and recalls one scene on a group. Returns the step prefix
    of each recalled scene -> N, and recalled scene id -> the group the chain recalls it on. The step comes from the
    scene the rule RECALLS (its appdata prefix), never from the prefix in the rule's name."""
    steps: dict[str, int] = {}
    player: dict[str, str] = {}
    for r in rules:
        name = str(r.get("name") or "")
        conds, acts = r.get("conditions"), r.get("actions")
        if not _ANIM_RULE.match(name) or not isinstance(conds, list) or not isinstance(acts, list):
            continue
        dx = {str(c.get("address", "")).rsplit("/", 1)[0] for c in conds
              if isinstance(c, Mapping) and c.get("operator") == "dx"}  # "/sensors/<step>/state"
        vals = [str(c.get("value", "")) for c in conds
                if isinstance(c, Mapping) and c.get("operator") == "eq"
                and str(c.get("address", "")).endswith("/status") and str(c.get("address", "")).rsplit("/", 1)[0] in dx]
        for a in acts:
            body = a.get("body") if isinstance(a, Mapping) else None
            m = _GROUP_ACTION.match(str(a.get("address", ""))) if isinstance(a, Mapping) else None
            sid = body.get("scene") if isinstance(body, Mapping) else None
            if m is None or not isinstance(sid, str):
                continue
            player.setdefault(sid, m.group(1))
            data = (scenes.get(sid) or {}).get("appdata")
            pm = _ANIM_DATA.match(str(data.get("data") or "")) if isinstance(data, Mapping) else None
            if pm and "rl:" not in name and len(vals) == 1 and vals[0].isdigit():  # rule condition values are strings
                steps.setdefault(pm.group(1), int(vals[0]))
    return steps, player


def own_address(meta: Mapping[str, Any]) -> str:
    """The bridge's own address for the page: what the app dials (`meta.ip`) only when it is a LAN IP, i.e. the
    bridge itself. A host name (`host.docker.internal`) or a loopback / link-local IP is a relay: "" (left out)."""
    ip = str(meta.get("ip") or "")
    try:
        a = ipaddress.ip_address(ip)
    except ValueError:
        return ""
    for x in (a, getattr(a, "ipv4_mapped", None)):  # ::ffff:127.0.0.1 is loopback too
        if x is not None and (x.is_loopback or x.is_link_local or x.is_unspecified):
            return ""
    return ip


def build_house(view: ViewSource) -> House:
    bridges: list[Bridge] = []
    step_of: dict[str, int | None] = {}
    for bid in view.bridge_ids():
        meta = view.bridge_meta(bid)
        name = str(meta.get("name") or bid)
        caps = meta.get("capabilities")
        b = Bridge(id=bid, name=name, slug=slug_for(name, bid), ip=own_address(meta),
                   apiversion=str(meta.get("apiversion") or ""), reachable=bool(meta.get("reachable")),
                   capabilities=caps if isinstance(caps, Mapping) else None, meta=meta)
        lights: dict[str, Light] = {}
        for lid, body in view.items(bid, "lights"):
            st = body.get("state") or {}
            lights[lid] = Light(bid=bid, id=lid, name=str(body.get("name") or lid),
                                product=str(body.get("productname") or body.get("type") or ""),
                                type=str(body.get("type") or ""), on=bool(st.get("on")),
                                bri=_int(st.get("bri")) or 254, reachable=st.get("reachable") is not False,
                                plug="plug" in str(body.get("type") or "").lower(), state=st,
                                rgb=light_rgb(st), body=body)
        b.lights = list(lights.values())
        groups: dict[str, Group] = {}
        for gid, g in view.items(bid, "groups"):
            if g.get("type") not in ("Room", "Zone"):
                continue
            members = [lights[i] for i in (g.get("lights") or []) if i in lights]
            grp = Group(bid=bid, id=gid, name=str(g.get("name") or gid), type=str(g.get("type")),
                        klass=str(g.get("class") or ""), lights=members, bridge=b)
            groups[gid] = grp
            if grp.type == "Room":
                for lt in members:
                    lt.rooms.append(grp)
        b.groups = list(groups.values())
        stored = dict(view.items(bid, SCENE_STATES))
        palettes = dict(view.items(bid, SCENE_PALETTES))
        for sid, s in view.items(bid, "scenes"):
            grp_ref = groups.get(str(s.get("group") or ""))
            row = stored.get(sid) or {}
            # a row read before the listing's latest edit is unread until the poll thread re-reads it
            ls = row.get("lightstates") if row.get("stamp") == scene_stamp(s) else None
            sc = Scene(bid=bid, id=sid, name=str(s.get("name") or sid), type=str(s.get("type") or ""),
                       group=grp_ref, lights=[lights[i] for i in (s.get("lights") or []) if i in lights],
                       owner=str(s.get("owner") or ""), locked=bool(s.get("locked")), slug=b.slug, body=s,
                       home=grp_ref, stored={str(k): v for k, v in ls.items() if isinstance(v, Mapping)}
                       if isinstance(ls, Mapping) else None, palette=_palette_row(palettes.get(sid), s))
            if sc.home is None and sc.lights and sc.tagged:
                want = {lt.id for lt in sc.lights}
                fits = [g for g in groups.values() if want <= {lt.id for lt in g.lights}]
                fits.sort(key=lambda g: (g.type != "Room", len(g.lights), g.id))
                sc.home = fits[0] if fits else None
            b.scenes.append(sc)
            if sc.home is not None:
                sc.home.scenes.append(sc)
        sensors = view.items(bid, "sensors")
        b.n_sensors = len(sensors)
        rules = view.items(bid, "rules")
        b.n_rules = len(rules)
        st_map, player = anim_steps((r for _, r in rules), dict(view.items(bid, "scenes")))
        for k, v in st_map.items():  # a prefix two chains number differently gets no number
            step_of[k] = v if step_of.get(k, v) == v else None
        for sc in b.scenes:  # a foreign LightScene step lives where its chain recalls it
            played_on = player.get(sc.id)
            if sc.anim_key is not None and played_on is not None:
                sc.chain = True
                if sc.home is None and played_on in groups:
                    sc.home = groups[played_on]
                    sc.home.scenes.append(sc)
        for grp in b.groups:
            grp.scenes.sort(key=lambda sc: sc.name.lower())
        by_sensor = rules_by_sensor(rules)
        for kind, ents in collapse_devices(sensors):
            pid, pbody = ents[0]
            dev = Device(bid=bid, id=pid, kind=kind, name=str(pbody.get("name") or pid),
                         product=str(pbody.get("productname") or KINDS[kind]), model=str(pbody.get("modelid") or ""),
                         entries=ents, bridge=b)
            dev.room, dev.room_by_name = room_from_rules(dev.name, [i for i, _ in ents], rules, b.groups, by_sensor)
            b.devices.append(dev)
        b.devices.sort(key=lambda d: d.name.lower())
        names = meta.get("owner_names")
        owner_names: Mapping[str, Any] = names if isinstance(names, Mapping) else {}
        ours = view.our_key_tokens(bid)
        b.rule_owners = {"iConnectHue": 0, "other app": 0, "Hue Bridge UI": 0}
        for _, r in rules:
            tok = str(r.get("owner") or "")
            b.rule_owners[owner_class(str(owner_names.get(tok, "")), tok, ours)] += 1
        bridges.append(b)
    # slugs are URL keys: two bridges whose names share a first word would make the second one's
    # links resolve to the first. Every colliding bridge falls back to its id (order-independent).
    taken = [b.slug for b in bridges]
    for b in bridges:
        if taken.count(b.slug) > 1:
            b.slug = b.id.lower()
            for sc in b.scenes:
                sc.slug = b.slug
    for b in bridges:  # a step's number comes from any chain in the house (the prefixes are the same in every room)
        for sc in b.scenes:
            if (key := sc.anim_key) is not None:
                sc.step = step_of.get(key)
    # one iConnectHue scene's copies share name + prefix on every bridge (measured 2026-11-22: the same xy values)
    _apply_families(sc for b in bridges for sc in b.scenes)
    return House(bridges)
