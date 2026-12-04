"""The frame renderer: pure and deterministic.

    frame(spec, t, seed, lights, gamuts=None) -> {light: (x, y, bri)}

`t` is seconds since the op started, `seed` the op's seed (journaled in `effect_intent`),
`lights` the op's planned lights in channel order. `bri` is in bridge units (1..254, a float; the
packet encoder scales it). `gamuts` maps a light to its v2 `color.gamut` triangle; xy is clamped
into it when given.

Candle: each light's brightness moves independently inside the band, a new seeded target every
`flicker_s`, linearly interpolated between targets; colour fixed. Palette cycle: each light walks
the palette, interpolating, looping last -> first, one lap per `period_s`; brightness follows the
same phase (a raised cosine across the band) so a light's brightness series identifies it.
`spread=offset` shifts light i by i/n of a lap. `order=random` draws a seeded permutation per lap.
"""

from __future__ import annotations

import hashlib
import math
import random
import struct
from collections.abc import Mapping, Sequence

from hue_bridge_ui.model.effects import Candle, Order, PaletteCycle, Spread
from hue_bridge_ui.writer.writer import gamut_clamp

__all__ = ["Frame", "frame", "is_effect_frame"]

Frame = dict[str, tuple[float, float, float]]


def _unit(seed: int, *key: int) -> float:
    """A deterministic number in [0, 1) for (seed, key...): no process state, no global PRNG."""
    h = hashlib.blake2b(struct.pack(f">q{len(key)}q", seed, *key), digest_size=8).digest()
    return int.from_bytes(h, "big") / 2.0**64


def _lerp(a: float, b: float, f: float) -> float:
    return a + (b - a) * f


def _candle(spec: Candle, t: float, seed: int, i: int) -> tuple[float, float, float]:
    lo, hi = spec.band
    pos = t / spec.flicker_s
    k = math.floor(pos)
    bri = _lerp(_lerp(lo, hi, _unit(seed, i, k)), _lerp(lo, hi, _unit(seed, i, k + 1)), pos - k)
    return spec.colour[0], spec.colour[1], bri


def _order(spec: PaletteCycle, seed: int, lap: int) -> list[int]:
    idx = list(range(len(spec.palette)))
    if spec.order is Order.random:
        random.Random(f"{seed}:{lap}").shuffle(idx)
    return idx


def _palette(spec: PaletteCycle, t: float, seed: int, i: int, n: int) -> tuple[float, float, float]:
    off = i / n if spec.spread is Spread.offset else 0.0
    pos = t / spec.period_s + off  # laps
    lap = math.floor(pos)
    phase = pos - lap
    m = len(spec.palette)
    seg = phase * m
    k = min(int(seg), m - 1)
    order = _order(spec, seed, lap)
    a = spec.palette[order[k]]
    b = spec.palette[order[k + 1]] if k + 1 < m else spec.palette[_order(spec, seed, lap + 1)[0]]
    f = seg - k
    lo, hi = spec.band
    bri = lo + (hi - lo) * (0.5 - 0.5 * math.cos(2 * math.pi * phase))
    return _lerp(a[0], b[0], f), _lerp(a[1], b[1], f), bri


def frame(spec: Candle | PaletteCycle, t: float, seed: int, lights: Sequence[str],
          gamuts: Mapping[str, Sequence[Sequence[float]]] | None = None) -> Frame:
    out: Frame = {}
    n = len(lights)
    for i, lid in enumerate(lights):
        if isinstance(spec, Candle):
            x, y, bri = _candle(spec, t, seed, i)
        elif isinstance(spec, PaletteCycle):
            x, y, bri = _palette(spec, t, seed, i, n)
        else:
            raise TypeError(f"not a host-streamed effect: {type(spec).__name__}")
        g = (gamuts or {}).get(lid)
        if g:
            x, y = gamut_clamp((x, y), g)
        out[lid] = (x, y, bri)
    return out


FRAME_XY_TOL = 2e-3  # bridge xy quantisation (1e-4) plus the clamp's approximation below
FRAME_F_STEPS = 400  # samples per palette segment: <= 0.85 bri between samples for 2 colours
FRAME_BRI_TOL = 2.0  # bri rounding (0.5) + one sample step + the bridge's own rounding


def is_effect_frame(spec: Candle | PaletteCycle, state: Mapping[str, object],
                    gamut: Sequence[Sequence[float]] | None = None) -> bool:
    """`state` (a light's v1 state) is a frame this effect could have streamed: on, xy mode, bri inside the band,
    xy the candle colour or a point between two palette colours (gamut-clamped as `frame` does). What the bridge
    commits into REST when it drops a stream it was fed is its last frame (measured); with the
    op's spec journaled, the reconciler recognises it without a `last_commanded` record."""
    xy, bri = state.get("xy"), state.get("bri")
    if state.get("on") is not True or state.get("colormode") != "xy" or not isinstance(bri, (int, float)) \
            or not (isinstance(xy, (list, tuple)) and len(xy) == 2):
        return False
    lo, hi = spec.band
    if not lo - 1 <= bri <= hi + 1:
        return False
    x, y = float(xy[0]), float(xy[1])

    def near(px: float, py: float) -> bool:
        if gamut:
            px, py = gamut_clamp((px, py), gamut)
        return abs(px - x) <= FRAME_XY_TOL and abs(py - y) <= FRAME_XY_TOL
    if isinstance(spec, Candle):
        return near(*spec.colour)
    pal = spec.palette
    m = len(pal)
    # brightness follows the SAME phase as the colour (`_palette`): a colour is ours only at the brightness the
    # effect pairs with it there
    segs: list[tuple[tuple[float, float], tuple[float, float], tuple[int, ...]]]
    if spec.order is Order.sequence:  # colour k only ever blends into k+1, the last into the first, in slot k
        segs = [(pal[k], pal[(k + 1) % m], (k,)) for k in range(m)]
    else:  # distinct entries may share coordinates; only the SAME entry is restricted to a lap boundary
        segs = [(a, b, tuple(range(m)) if i != j else (m - 1,))
                for i, a in enumerate(pal) for j, b in enumerate(pal)]

    def bri_at(phase: float) -> float:
        return lo + (hi - lo) * (0.5 - 0.5 * math.cos(2 * math.pi * phase))
    return any(near(_lerp(a[0], b[0], j / FRAME_F_STEPS), _lerp(a[1], b[1], j / FRAME_F_STEPS))
               and any(abs(bri_at((k + j / FRAME_F_STEPS) / m) - bri) <= FRAME_BRI_TOL for k in slots)
               for a, b, slots in segs for j in range(FRAME_F_STEPS + 1))
