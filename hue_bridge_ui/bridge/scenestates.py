"""Scene light-states cache (`SCENE_STATES` rows of `ResourceCache`).

The v1 scene list (`GET /scenes`, read on every 30 s poll) omits `lightstates`; only `GET /scenes/<id>` returns
them. Scene cards paint from what a scene stores, so the poll thread reads each scene once and keeps the result:

* a row is keyed by the scene id and stamped with `scene_stamp(listing body)`; a scene whose listing stamp
  changes (the bridge bumps `lastupdated` on every scene PUT) or that disappears is dropped first, all of them,
  before any read, so a page never paints a stale stamp for longer than one pass;
* then at most `budget` missing scenes are read per pass (GET only), so warming a bridge's ~180 scenes is spread
  over a few polls and an unchanged house costs zero extra requests;
* a body without a `lightstates` mapping is stored as `lightstates: None` ("read, nothing usable") so it is not
  re-read every pass;
* a read that fails for that scene alone (the bridge answers an error body, a malformed or non-JSON reply, a 404)
  skips the scene and the pass goes on, so one bad scene never starves the scenes after it. With a `misses` map
  (the poller keeps one per bridge) the scene is then left alone for `MISS_BACKOFF_S` seconds, doubling per failure
  up to `MISS_BACKOFF_MAX_S`, and tried afresh as soon as its listing stamp changes; a bridge-wide failure (no
  connection, timeout, TLS pin, any other HTTP status) still ends the pass (the next poll retries).

Palettes (`SCENE_PALETTES` rows): a dynamic / gallery scene keeps colours in its CLIP v2 `palette`, which no v1 read
carries (a "Rainbow" can store no colour per light at all). One `GET /clip/v2/resource/scene` returns every scene's
palette, so when any listed scene lacks a palette row (or its listing stamp changed), the pass spends ONE read of its
budget on that list and writes a row for every listed scene (`palette: None` when it has none, or no v2 twin). Rows
are keyed by the v1 id (`id_v1`) and stamped like the light-state rows; an unchanged house costs zero requests. A
failure of that read is handled as a scene read is: bridge-wide ends the pass, anything else backs off
(`PALETTE_MISS`, same doubling) without ending it. A reader without `get_v2` (a fake, an engine) reads no palettes.

Page loads never call the bridge for this: they read the rows.
"""

from __future__ import annotations

import time
from collections.abc import Callable, Mapping, MutableMapping
from dataclasses import dataclass
from typing import Any, Protocol, runtime_checkable

from hue_bridge_ui.bridge.cache import SCENE_PALETTES, SCENE_STATES, ResourceCache
from hue_bridge_ui.bridge.client import BridgeError, PinError
from hue_bridge_ui.core.scenestamp import scene_stamp

__all__ = ["MISS_BACKOFF_MAX_S", "MISS_BACKOFF_S", "PALETTE_MISS", "SCENE_READS_PER_PASS", "Miss", "PaletteReader",
           "SceneReader", "fill", "palette_of", "scene_stamp", "seed", "seed_actions", "seed_palettes"]

SCENE_READS_PER_PASS = 40
MISS_BACKOFF_S = 300.0  # first wait after a scene's own read failed; doubles per failure
MISS_BACKOFF_MAX_S = 6 * 3600.0
PALETTE_MISS = "#clip/v2 scene"  # the `misses` key of the palette list read (no v1 scene id has '#' or ' ')


@dataclass
class Miss:
    """A scene whose own read failed: the listing stamp it failed at, how many times, and when to try again."""

    stamp: str
    fails: int
    until: float


class SceneReader(Protocol):
    def get_class(self, cls: str) -> dict[str, Any]: ...


@runtime_checkable
class PaletteReader(Protocol):
    def get_v2(self, rtype: str, rid: str | None = None) -> list[dict[str, Any]]: ...


def _bri(entry: Mapping[str, Any]) -> int | None:
    d = entry.get("dimming")
    b = d.get("brightness") if isinstance(d, Mapping) else entry.get("brightness")
    if isinstance(b, bool) or not isinstance(b, (int, float)):
        return None
    return max(1, min(254, round(float(b) * 254 / 100)))


def palette_of(scene: object) -> list[dict[str, Any]] | None:
    """A v2 scene's `palette` as display entries, in palette order: `{"xy": [x, y], "bri"?}` per colour entry, then
    `{"ct": mirek, "bri"?}` per colour-temperature entry, then `{"bri": n}` per dimming-only entry (`bri` on the v1
    1..254 scale), then `{"effect": name}` per effect (`effects` / `effects_v2`: a "Rainbow" scene stores no colour,
    only the bridge's `prism` effect). None when the palette has none of these."""
    pal = scene.get("palette") if isinstance(scene, Mapping) else None
    if not isinstance(pal, Mapping):
        return None
    out: list[dict[str, Any]] = []
    for e in pal.get("color") or []:
        xy = (e.get("color") or {}).get("xy") if isinstance(e, Mapping) else None
        if isinstance(xy, Mapping) and all(isinstance(xy.get(k), (int, float)) for k in ("x", "y")):
            b = _bri(e)
            out.append({"xy": [float(xy["x"]), float(xy["y"])], **({"bri": b} if b is not None else {})})
    for e in pal.get("color_temperature") or []:
        ct = (e.get("color_temperature") or {}).get("mirek") if isinstance(e, Mapping) else None
        if isinstance(ct, int) and not isinstance(ct, bool):
            b = _bri(e)
            out.append({"ct": ct, **({"bri": b} if b is not None else {})})
    for e in pal.get("dimming") or []:
        b = _bri(e) if isinstance(e, Mapping) else None
        if b is not None:
            out.append({"bri": b})
    for e in [*(pal.get("effects") or []), *(pal.get("effects_v2") or [])]:
        act = e.get("action") if isinstance(e, Mapping) and isinstance(e.get("action"), Mapping) else e
        name = act.get("effect") if isinstance(act, Mapping) else None
        if isinstance(name, str) and name and {"effect": name} not in out:
            out.append({"effect": name})
    return out or None


def _v1_id(scene: Mapping[str, Any]) -> str | None:
    ref = scene.get("id_v1")
    if isinstance(ref, str) and ref.startswith("/scenes/"):
        return ref[len("/scenes/"):]
    return None


def _write_palettes(cache: ResourceCache, bridge_id: str, scenes: Mapping[str, Mapping[str, Any]],
                    v2: list[dict[str, Any]]) -> int:
    by_v1 = {sid: s for s in v2 if (sid := _v1_id(s)) is not None}
    for sid, body in scenes.items():
        cache.upsert(bridge_id, SCENE_PALETTES, sid, {"stamp": scene_stamp(body), "palette": palette_of(by_v1.get(sid))})
    return len(scenes)


def _palette_pass(reader: object, cache: ResourceCache, bridge_id: str, scenes: Mapping[str, Mapping[str, Any]],
                  misses: MutableMapping[str, Miss], now: float) -> tuple[int, bool]:
    """Drop stale palette rows; when any listed scene lacks one, read the v2 scene list once. Returns (GETs made,
    end the pass)."""
    for sid, row in cache.items(bridge_id, SCENE_PALETTES):
        body = scenes.get(sid)
        if body is None or row.get("stamp") != scene_stamp(body):
            cache.discard(bridge_id, SCENE_PALETTES, sid)
    have = {sid for sid, _ in cache.items(bridge_id, SCENE_PALETTES)}
    m = misses.get(PALETTE_MISS)
    if not isinstance(reader, PaletteReader) or have >= set(scenes) or (m is not None and m.until > now):
        return 0, False
    try:
        v2 = reader.get_v2("scene")
    except Exception as e:  # display-only: never raises out of the poll thread
        if _palette_bridge_wide(e):
            return 1, True
        fails = m.fails + 1 if m is not None else 1
        misses[PALETTE_MISS] = Miss("", fails, now + min(MISS_BACKOFF_MAX_S, MISS_BACKOFF_S * 2 ** (fails - 1)))
        return 1, False
    misses.pop(PALETTE_MISS, None)
    _write_palettes(cache, bridge_id, scenes, v2)
    return 1, False


def _states(body: object) -> dict[str, Any] | None:
    ls = body.get("lightstates") if isinstance(body, Mapping) else None
    if not isinstance(ls, Mapping):
        return None
    return {str(k): dict(v) for k, v in ls.items() if isinstance(v, Mapping)}


def _bridge_wide(e: Exception) -> bool:
    """The failure says nothing about this scene (the bridge could not be read at all): end the pass. A transport
    or status failure carries a `v1 GET: <reason>` diagnostic (`client._read_error`); only a non-JSON reply or a
    404 among those is the scene's own. An error envelope (no diagnostic) or any non-BridgeError is the scene's."""
    if isinstance(e, PinError):
        return True
    if not isinstance(e, BridgeError) or not e.diagnostic:
        return False
    reason = e.diagnostic.partition(": ")[2]
    return reason not in ("invalid_json", "HTTP 404")


def _palette_bridge_wide(e: Exception) -> bool:
    """The v2 list read: only a TLS pin or transport failure says the bridge is unreadable; an HTTP status, a
    non-JSON reply or a bad envelope is about the v2 scene list (backed off, the v1 reads go on)."""
    if isinstance(e, PinError):
        return True
    if not isinstance(e, BridgeError) or not e.diagnostic:
        return False
    reason = e.diagnostic.partition(": ")[2]
    return not (reason == "invalid_json" or reason.startswith(("HTTP ", "invalid_envelope")))


def fill(reader: SceneReader, cache: ResourceCache, bridge_id: str, budget: int = SCENE_READS_PER_PASS,
         misses: MutableMapping[str, Miss] | None = None, clock: Callable[[], float] = time.time) -> int:
    """One pass: drop stale/vanished rows, read the palette list when a scene lacks a palette row, then read up to
    `budget` missing scenes (the palette read counts against `budget`). Returns GETs made."""
    scenes = dict(cache.items(bridge_id, "scenes"))
    misses = {} if misses is None else misses
    for sid in [sid for sid, m in misses.items()
                if sid != PALETTE_MISS and (sid not in scenes or m.stamp != scene_stamp(scenes[sid]))]:
        del misses[sid]  # gone, or edited since it failed: try it afresh
    now = clock()
    for sid, row in cache.items(bridge_id, SCENE_STATES):
        body = scenes.get(sid)
        if body is None or row.get("stamp") != scene_stamp(body):
            cache.discard(bridge_id, SCENE_STATES, sid)
    reads, end = _palette_pass(reader, cache, bridge_id, scenes, misses, now) if budget > 0 else (0, False)
    if end:
        return reads
    have = {sid for sid, _ in cache.items(bridge_id, SCENE_STATES)}
    for sid, body in scenes.items():
        if reads >= budget:
            break
        if sid in have or (sid in misses and misses[sid].until > now):
            continue
        stamp = scene_stamp(body)
        reads += 1
        try:
            got = reader.get_class(f"scenes/{sid}")
        except Exception as e:  # display-only: never raises out of the poll thread
            if _bridge_wide(e):
                break
            fails = misses[sid].fails + 1 if sid in misses else 1
            misses[sid] = Miss(stamp, fails, now + min(MISS_BACKOFF_MAX_S, MISS_BACKOFF_S * 2 ** (fails - 1)))
            continue
        misses.pop(sid, None)
        cache.upsert(bridge_id, SCENE_STATES, sid, {"stamp": stamp, "lightstates": _states(got)})
    return reads


def seed(cache: ResourceCache, bridge_id: str, lightstates: Mapping[str, Any]) -> int:
    """Offline mode: rows from a tokenised dump (`{scene id: lightstates}`) for scenes the cache lists."""
    n = 0
    for sid, body in cache.items(bridge_id, "scenes"):
        ls = _states({"lightstates": lightstates.get(sid)})
        if ls is not None:
            cache.upsert(bridge_id, SCENE_STATES, sid, {"stamp": scene_stamp(body), "lightstates": ls})
            n += 1
    return n


def _action_state(act: Mapping[str, Any]) -> dict[str, Any]:
    """One v2 scene action as the v1 light-state a `GET /scenes/<id>` returns: `on`, `bri` (1..254), `xy` or `ct`."""
    st: dict[str, Any] = {}
    on = act.get("on")
    if isinstance(on, Mapping) and isinstance(on.get("on"), bool):
        st["on"] = on["on"]
    b = _bri(act) if isinstance(act.get("dimming"), Mapping) else None
    if b is not None:
        st["bri"] = b
    col = act.get("color")
    xy = col.get("xy") if isinstance(col, Mapping) else None
    ct = act.get("color_temperature")
    mirek = ct.get("mirek") if isinstance(ct, Mapping) else None
    if isinstance(xy, Mapping) and all(isinstance(xy.get(k), (int, float)) for k in ("x", "y")):
        st["xy"] = [float(xy["x"]), float(xy["y"])]
    elif isinstance(mirek, int) and not isinstance(mirek, bool):
        st["ct"] = mirek
    return st


def seed_actions(cache: ResourceCache, bridge_id: str, v2: list[Any]) -> int:
    """Offline mode: light-state rows from a tokenised v2 dump's scene `actions` (each target light mapped to its v1
    id through the dump's `light` resources), for listed scenes that have no row yet (a light-states file wins)."""
    lid = {r["id"]: ref[len("/lights/"):] for r in v2 if isinstance(r, dict) and r.get("type") == "light"
           and isinstance(ref := r.get("id_v1"), str) and ref.startswith("/lights/")}
    by_v1 = {sid: s for s in v2 if isinstance(s, dict) and s.get("type") == "scene" and (sid := _v1_id(s)) is not None}
    have = {sid for sid, _ in cache.items(bridge_id, SCENE_STATES)}
    n = 0
    for sid, body in cache.items(bridge_id, "scenes"):
        scene = by_v1.get(sid)
        if sid in have or scene is None:
            continue
        ls: dict[str, Any] = {}
        for a in scene.get("actions") or []:
            tgt = a.get("target") if isinstance(a, Mapping) else None
            light = lid.get(tgt.get("rid")) if isinstance(tgt, Mapping) else None
            if light is not None and isinstance(a.get("action"), Mapping):
                ls[light] = _action_state(a["action"])
        if ls:
            cache.upsert(bridge_id, SCENE_STATES, sid, {"stamp": scene_stamp(body), "lightstates": ls})
            n += 1
    return n


def seed_palettes(cache: ResourceCache, bridge_id: str, v2: list[Any]) -> int:
    """Offline mode: palette rows from a tokenised v2 dump (its `scene` resources) for every scene the cache lists."""
    return _write_palettes(cache, bridge_id, dict(cache.items(bridge_id, "scenes")),
                           [r for r in v2 if isinstance(r, dict) and r.get("type") == "scene"])
