"""Replay a staged import on the own engine, offline (the "actual replay" half of `hue_bridge_ui.importer.stage`).

`Replay(stage_dir)` copies the stage into a scratch dir (the stage itself is never opened for writing), opens a
real `hue_bridge_ui.engine.core.Engine` on the copy with a virtual clock, and connects it to `Loopback`: an in-process
Z2M stand-in built ONLY from the staged hardware map (`import:hardware`, `lightmap`, `sensormap`) and the staged
light states. A press then runs through the engine's own ingest -> evaluation -> write door -> publish path.

    python -m hue_bridge_ui.importer.replay --state <stage dir>   # every staged switch: each button, press + release
"""

from __future__ import annotations

import argparse
import json
import shutil
import sys
import tempfile
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from pathlib import Path
from typing import Any

from hue_bridge_ui.engine.clock import VirtualClock, default_tz
from hue_bridge_ui.engine.core import Engine, EngineConfig
from hue_bridge_ui.engine.devices import ACTIONS, SWITCH_MODELS
from hue_bridge_ui.engine.mqtt import DEFAULT_BASE, Message
from hue_bridge_ui.engine.store import Store

__all__ = ["BUTTONS", "GESTURES", "Loopback", "Replay", "firings", "main", "z2m_devices", "z2m_state"]

REPLAY_BRIDGE_ID = "02000000005747A0"  # a scratch engine identity: never a real bridge's
BUTTONS = ("on", "up", "down", "off")
GESTURES = {"short": ("press", "press_release"), "long": ("press", "hold", "hold_release")}
_FEATURES = {
    "state": {"type": "binary", "name": "state", "property": "state", "access": 7, "value_on": "ON", "value_off": "OFF"},
    "brightness": {"type": "numeric", "name": "brightness", "property": "brightness", "access": 7, "value_min": 0,
                   "value_max": 254},
    "color_temp": {"type": "numeric", "name": "color_temp", "property": "color_temp", "access": 7, "value_min": 153,
                   "value_max": 500},
    "color_xy": {"type": "composite", "name": "color_xy", "property": "color", "access": 7, "features": [
        {"type": "numeric", "name": "x", "property": "x", "access": 7},
        {"type": "numeric", "name": "y", "property": "y", "access": 7}]},
}
_BY_TYPE = {"Extended color light": ("state", "brightness", "color_temp", "color_xy"),
            "Color light": ("state", "brightness", "color_xy"),
            "Color temperature light": ("state", "brightness", "color_temp"),
            "Dimmable light": ("state", "brightness")}


def _features(light: Mapping[str, Any]) -> list[dict[str, Any]]:
    names = _BY_TYPE.get(str(light.get("type")), ("state",))
    out = [dict(_FEATURES[n]) for n in names]
    ct = ((light.get("capabilities") or {}).get("control") or {}).get("ct")
    for f in out:
        if f["name"] == "color_temp" and isinstance(ct, Mapping):
            f["value_min"], f["value_max"] = int(ct.get("min", 153)), int(ct.get("max", 500))
    return out


def z2m_devices(res: Mapping[str, Mapping[str, Any]], meta: Mapping[str, Any]) -> list[dict[str, Any]]:
    """The `bridge/devices` payload the staged hardware map describes (lights + the switches/motion it binds)."""
    hw: Mapping[str, Mapping[str, Any]] = meta.get("import:hardware") or {}
    out: dict[str, dict[str, Any]] = {}
    for ieee, lid in sorted((meta.get("lightmap") or {}).items()):
        light = res.get("lights", {}).get(lid) or {}
        out[ieee] = {"friendly_name": f"light {lid}", "ieee_address": ieee, "model_id": light.get("modelid", ""),
                     "manufacturer": light.get("manufacturername", ""), "type": "Router",
                     "definition": {"model": light.get("modelid", ""), "description": str(light.get("productname", "")),
                                    "exposes": [{"type": "light", "features": _features(light)}]}}
    for key, sid in sorted((meta.get("sensormap") or {}).items()):
        ieee, _, kind = key.partition("/")
        h = hw.get(f"sensors/{sid}") or {}
        d = out.setdefault(ieee, {"friendly_name": f"sensor {sid}", "ieee_address": ieee,
                                  "model_id": h.get("modelid", ""), "type": "EndDevice",
                                  "definition": {"model": h.get("modelid", ""), "description": "", "exposes": []}})
        ex = d["definition"]["exposes"]
        if kind == "switch":
            ex.append({"type": "enum", "name": "action", "property": "action", "access": 1})
        elif kind == "presence":
            ex.append({"type": "binary", "name": "occupancy", "property": "occupancy", "access": 1})
        elif kind == "lightlevel":
            ex.append({"type": "numeric", "name": "illuminance", "property": "illuminance", "access": 1})
    return list(out.values())


def z2m_state(st: Mapping[str, Any]) -> dict[str, Any]:
    """A v1 light state -> the Z2M state message the bulb would report."""
    out: dict[str, Any] = {"state": "ON" if st.get("on") else "OFF", "linkquality": 120}
    if isinstance(st.get("bri"), int):
        out["brightness"] = st["bri"]
    if isinstance(st.get("ct"), int):
        out["color_temp"] = st["ct"]
    if isinstance(st.get("xy"), list) and len(st["xy"]) == 2:
        out["color"] = {"x": st["xy"][0], "y": st["xy"][1]}
    mode = {"ct": "color_temp", "xy": "xy", "hs": "hs"}.get(str(st.get("colormode")))
    if mode:
        out["color_mode"] = mode
    return out


class Loopback:
    """The engine's `Transport`, in process: retained bridge topics on connect, a `/set` merged and echoed."""

    def __init__(self, devices: list[dict[str, Any]], states: Mapping[str, dict[str, Any]],
                 groups: list[dict[str, Any]] | None = None, base: str = DEFAULT_BASE) -> None:
        self.devices, self.state, self.groups, self.base = devices, {k: dict(v) for k, v in states.items()}, \
            list(groups or []), base
        self.published: list[tuple[str, dict[str, Any]]] = []
        self._on_message: Callable[[Message], None] | None = None

    def _deliver(self, topic: str, payload: Any, retain: bool = False) -> None:
        assert self._on_message is not None
        self._on_message(Message(f"{self.base}/{topic}", json.dumps(payload).encode(), retain, False, 0))

    def connect(self, on_message: Callable[[Message], None], on_state: Callable[[bool], None]) -> None:
        self._on_message = on_message
        on_state(True)
        self._deliver("bridge/state", {"state": "online"}, True)
        self._deliver("bridge/info", {"config": {"advanced": {"output": "json", "legacy_api": False}}}, True)
        self._deliver("bridge/devices", self.devices, True)
        self._deliver("bridge/groups", self.groups, True)
        for ieee, st in sorted(self.state.items()):
            self._deliver(ieee, st, True)

    def publish(self, topic: str, payload: bytes) -> bool:
        body = json.loads(payload)
        self.published.append((topic, body))
        rest = topic[len(self.base) + 1:] if topic.startswith(self.base + "/") else ""
        parts = [self.base, *rest.split("/")]  # a nested base (`home/zigbee2mqtt`) parses like the default
        if len(parts) == 3 and parts[2] == "set" and parts[1] in self.state:
            st = self.state[parts[1]]
            for k in ("state", "brightness", "color_temp", "color"):
                if k in body:
                    st[k] = body[k]
            if "color_temp" in body:
                st["color_mode"] = "color_temp"
            if "color" in body:
                st["color_mode"] = "xy"
            self._deliver(parts[1], dict(st))
        elif len(parts) == 3 and parts[2] == "get" and parts[1] in self.state:
            self._deliver(parts[1], dict(self.state[parts[1]]))
        return True

    def close(self) -> None:
        self._on_message = None

    def press(self, ieee: str, action: str) -> None:
        self._deliver(ieee, {"action": action, "battery": 90, "linkquality": 80})


def _failed(publish: Any) -> bool:
    """An action outcome (`ok`, `none`, `refused:<type>`, `ok,dropped`...) in which some part did not go out."""
    return any(p.startswith(("refused", "quarantined_scene")) or p == "dropped" for p in str(publish).split(","))


def firings(records: Sequence[Mapping[str, Any]], quarantined: frozenset[str] = frozenset()) -> list[dict[str, Any]]:
    """Each rule firing in `records` with its per-action outcome: `ok`, `partial` (some action failed),
    `refused` (every action failed) or `interrupted` (no result was written). A firing is not proof its actions ran.
    An action that recalls a scene in `quarantined` counts as failed (`quarantined_scene:<id>`): the engine accepts
    the recall, but a quarantined scene has no executable light states, so nothing was restored."""
    intents = {r["seq"]: r for r in records if r.get("kind") == "intent"}
    out: dict[int, dict[str, Any]] = {s: {"rule": r.get("rule_id"), "outcome": "interrupted", "failed": []}
                                      for s, r in intents.items()}
    for r in records:
        if r.get("kind") != "result" or r.get("of") not in out:
            continue
        planned = list(intents[r["of"]].get("planned") or [])
        acts = [dict(a) for a in r.get("actions") or []]
        for i, a in enumerate(acts):
            body = (planned[i].get("body") if i < len(planned) else None) or {}
            if isinstance(body, Mapping) and str(body.get("scene")) in quarantined:
                a["publish"] = f"quarantined_scene:{body['scene']}"
        bad = [{"address": a.get("address"), "publish": a.get("publish")} for a in acts if _failed(a.get("publish"))]
        f = out[r["of"]]
        f["failed"] = bad
        went_out = any(not _failed(p) for a in acts for p in str(a.get("publish")).split(","))
        f["outcome"] = "ok" if not bad else ("partial" if went_out else "refused")
    return [out[s] for s in sorted(out)]


class Replay:
    def __init__(self, stage_dir: Path, workdir: Path | None = None) -> None:
        self._tmp = tempfile.TemporaryDirectory(prefix="hue-bridge-ui-replay-") if workdir is None else None
        root = Path(self._tmp.name) if self._tmp is not None else workdir
        assert root is not None
        self.dir = root / "engine"
        if self.dir.resolve().is_relative_to(Path(stage_dir).resolve()):
            raise ValueError(f"replay workdir {root} is inside the stage {stage_dir}; replay never writes there")
        shutil.copytree(stage_dir, self.dir, ignore=shutil.ignore_patterns("import-ledger.json", ".import-ledger.*",
                                                                          "*.lock"))
        st = Store(self.dir)  # read the copy for the hardware map, then hand it to the engine
        try:
            res, meta = {c: dict(v) for c, v in st.res.items()}, dict(st.meta)
        finally:
            st.close()
        self.lightmap: dict[str, str] = dict(meta.get("lightmap") or {})
        self.sensormap: dict[str, str] = dict(meta.get("sensormap") or {})
        self.quarantined_scenes = frozenset(sid for sid, b in (res.get("scenes") or {}).items()
                                            if "quarantine" in ((b or {}).get("_import") or {}))
        states = {ieee: z2m_state((res["lights"].get(lid) or {}).get("state") or {})
                  for ieee, lid in self.lightmap.items()}
        self.z2m = Loopback(z2m_devices(res, meta), states)
        self.clock = VirtualClock(tz=default_tz())  # the engine's own default zone
        self.engine = Engine(EngineConfig(REPLAY_BRIDGE_ID, enabled=True), state_dir=self.dir, clock=self.clock,
                             transport=self.z2m)
        self.engine.connect()
        self.settle(0.5)
        while self.engine.gate() is not None and self.clock.now < 15:
            self.settle(0.5)

    def settle(self, seconds: float = 0.0) -> None:
        self.engine.pump()
        if seconds:
            self.engine.advance(seconds)

    def switches(self) -> list[tuple[str, str]]:
        """(sensor id, ieee) of every staged switch the engine has an adapter for."""
        out = []
        for key, sid in sorted(self.sensormap.items(), key=lambda kv: int(kv[1])):
            ieee, _, kind = key.partition("/")
            dev = self.engine.devices.get(ieee)
            if kind == "switch" and dev is not None and dev.model in SWITCH_MODELS:
                out.append((sid, ieee))
        return out

    def buttons(self, ieee: str) -> tuple[str, ...]:
        """A switch's buttons, from its model's action table (dimmer on/up/down/off, wall switch left/right,
        tap dial button_1..4)."""
        dev = self.engine.devices.get(ieee)
        table = ACTIONS.get(dev.model, {}) if dev is not None else {}
        return tuple(a.removesuffix("_press") for a in table if a.endswith("_press"))

    def press(self, ieee: str, button: str, *, gesture: str = "short", settle_s: float = 2.0) -> dict[str, Any]:
        """A real gesture (`short`: press + short release; `long`: press, hold, long release), then `settle_s` of
        virtual time for timers."""
        fired0, pub0, seq0 = len(self.engine.fired), len(self.z2m.published), self.engine.fires.seq
        for g in GESTURES[gesture]:
            self.z2m.press(ieee, f"{button}_{g}")
            self.settle(0.8 if g == "hold" else 0.2)
        self.settle(settle_s)
        fired = [rid for _, rid in self.engine.fired[fired0:]]
        return {"fired": fired, "published": self.z2m.published[pub0:],
                "firings": firings(self.engine.fires.since(seq0), self.quarantined_scenes)}

    def light_states(self) -> dict[str, dict[str, Any]]:
        return {lid: dict(self.engine.res["lights"][lid]["state"]) for lid in sorted(self.engine.res["lights"], key=int)}

    def close(self) -> None:
        self.engine.store.close()
        if self._tmp is not None:
            self._tmp.cleanup()

    def __enter__(self) -> Replay:
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def main(argv: Sequence[str] | None = None) -> int:
    ap = argparse.ArgumentParser(prog="python -m hue_bridge_ui.importer.replay", description=__doc__.split("\n")[0])
    ap.add_argument("--state", type=Path, required=True, help="a stage dir (read only: replay runs on a copy)")
    ap.add_argument("--settle", type=float, default=2.0)
    a = ap.parse_args(argv)
    rows = []
    with Replay(a.state) as rp:
        gate = rp.engine.gate()
        if gate is not None:
            print(f"REFUSED: engine gate stays shut on the copy: {gate}", file=sys.stderr)
            return 2
        for sid, ieee in rp.switches():
            for b in rp.buttons(ieee):
                for g in GESTURES:
                    r = rp.press(ieee, b, gesture=g, settle_s=a.settle)
                    rows.append({"sensor": sid, "button": b, "gesture": g, "fired": r["fired"],
                                 "published": len(r["published"]), "firings": r["firings"]})
        print(json.dumps({"switches": len(rp.switches()), "presses": len(rows),
                          "presses_firing": sum(1 for r in rows if r["fired"]),
                          "rules_fired": len({x for r in rows for x in r["fired"]}),
                          "publishes": sum(r["published"] for r in rows),
                          "firing_outcomes": dict(sorted(Counter(f["outcome"] for r in rows
                                                                 for f in r["firings"]).items())),
                          "actions_failed": sum(len(f["failed"]) for r in rows for f in r["firings"]),
                          "alerts": sorted({k for k, _ in rp.engine.alerts}), "rows": rows}, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
