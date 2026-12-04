"""Device table + Z2M <-> v1 mapping.

Lights and the event model came first; this module now carries every owned accessory model of the
four-bridge baseline (RWL022 dimmer, RDM001/RDM004 wall switch module, RDM002 tap dial with its rotary, SML003/SML004
motion + light level; SOC001 known with no v1 sensor).
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Any

from hue_bridge_ui.core.buttons import GESTURE_CODES, buttonevent

__all__ = ["ACTIONS", "ALERTS", "Device", "IGNORED_ACTIONS", "NO_V1_MODELS", "ONOFF_PLUG_MODELS", "ROTARY_MODELS",
           "SWITCH_ACTIONS", "light_body", "lightlevel_of", "lightlevel_from", "parse_devices", "rotary_of", "set_body",
           "state_from_z2m"]

_GESTURE_SUFFIX = {"press": "press", "hold": "hold", "press_release": "short_release",
                   "hold_release": "long_release"}


def _table(buttons: Mapping[str, int]) -> Mapping[str, int]:
    return MappingProxyType({f"{b}_{suffix}": buttonevent(n, GESTURE_CODES[g])
                             for b, n in buttons.items() for suffix, g in _GESTURE_SUFFIX.items()})


# Per-model Z2M `action` -> v1 `buttonevent`. Vocabularies read from zigbee-herdsman-converters
# 26.125.0 (pinned by Zigbee2MQTT 2.14.3), `philips.fz.hue_dimmer_switch` / `hue_tap_dial` / `hue_wall_switch`: each
# maps the Hue notification's type 0/1/2/3 to press/hold/press_release/hold_release, and the device itself repeats
# `hold` while held (the engine never synthesises one). The bridge's v1 `long_press` (x004 dimmer, x010 dial) has no
# Z2M counterpart (the converter does not tell a first hold from a repeat): never produced.
SWITCH_ACTIONS: Mapping[str, int] = _table({"on": 1, "up": 2, "down": 3, "off": 4})  # RWL020/021/022
_DIAL_ACTIONS = _table({f"button_{n}": n for n in range(1, 5)})  # RDM002 tap dial buttons 1-4
_WALL_ACTIONS = _table({"left": 1, "right": 2})  # RDM001 / RDM004 wall switch module (one definition in Z2M)
ACTIONS: Mapping[str, Mapping[str, int]] = MappingProxyType({
    "RWL020": SWITCH_ACTIONS, "RWL021": SWITCH_ACTIONS, "RWL022": SWITCH_ACTIONS,
    "RDM002": _DIAL_ACTIONS, "RDM001": _WALL_ACTIONS, "RDM004": _WALL_ACTIONS})
# action values each model's converter emits that the bridge has no v1 event for: counted `ingest_ignored`
IGNORED_ACTIONS: Mapping[str, frozenset[str]] = MappingProxyType({
    **{m: frozenset({"recall_0", "recall_1"}) for m in ("RWL020", "RWL021", "RWL022")},  # fz.command_recall
    "RDM002": frozenset({"brightness_step_up", "brightness_step_down"}),  # fz.command_step, derived from the dial
    **{m: frozenset({"toggle", "brightness_move_up", "brightness_move_down", "brightness_stop"})
       for m in ("RDM001", "RDM004")}})  # genOnOff/genLevelCtrl commands in a device mode bound to lights
ROTARY_MODELS = frozenset({"RDM002"})  # a second v1 sensor, `ZLLRelativeRotary`
ROTARY_DURATION_MS = 400  # v1 `expectedeventduration` (the bridge's `repeatintervals` for the dial)
ROTARY_SCALE = 4  # v1 `expectedrotation` = +/- steps x 4; not yet checked against a paired dial
_DIAL = re.compile(r"dial_rotate_(left|right)_(step|slow|fast)")
# Owned models with no v1 sensor on the bridge either (the bridges' v1 `sensors` list has no SOC001 entry; v2 only):
# known, never exposed, counted `ingest_ignored` (not `ingest_unknown`, which means a vocabulary change)
NO_V1_MODELS = frozenset({"SOC001"})
_ALERT_EFFECT = {"select": "blink", "lselect": "breathe", "none": "stop_effect"}  # v1 alert -> Z2M effect
ALERTS = frozenset(_ALERT_EFFECT)  # the v1 `alert` values; anything else is error 7
SWITCH_MODELS = frozenset(ACTIONS)
MOTION_MODELS = frozenset({"SML001", "SML002", "SML003", "SML004"})
# Hue smart plugs whose Z2M definition is `philips.m.onOff()`: one top-level `switch` expose (binary `state`,
# ON/OFF/TOGGLE, access 7) + `power_on_behavior`, no `light` expose. Verified against zigbee-herdsman-converters
# 26.125.0 (the converter pinned by Zigbee2MQTT 2.14.3): `zigbeeModel: ["LOM002", "LOM004", "LOM010"]`,
# model 9290022407 "Hue smart plug bluetooth". Catalogue evidence, not a paired device. Mapped on/off only;
# every other `switch` expose (relays, third-party plugs, multi-endpoint switches) stays unsupported.
ONOFF_PLUG_MODELS = frozenset({"LOM002", "LOM004", "LOM010"})


@dataclass
class Device:
    ieee: str
    name: str
    model: str
    kind: str  # light | switch | motion | ignored (owned, no v1 sensor) | unsupported
    manufacturer: str = ""
    description: str = ""
    features: dict[str, dict[str, Any]] = field(default_factory=dict)  # light feature name -> expose
    onoff_only: bool = False  # a plug carried as a v1 "On/Off plug-in unit": only `on` is ever published


    def ct_range(self) -> tuple[int, int] | None:
        f = self.features.get("color_temp")
        if f is None:
            return None
        return int(f.get("value_min", 153)), int(f.get("value_max", 500))


def parse_devices(payload: Any) -> dict[str, Device]:
    out: dict[str, Device] = {}
    for d in payload if isinstance(payload, list) else []:
        if not isinstance(d, Mapping) or d.get("type") == "Coordinator":
            continue
        ieee = str(d.get("ieee_address") or "")
        if not ieee:
            continue
        defn = d.get("definition") if isinstance(d.get("definition"), Mapping) else {}
        model = str(d.get("model_id") or (defn or {}).get("model") or "")
        exposes = (defn or {}).get("exposes") or []
        feats: dict[str, dict[str, Any]] = {}
        names: set[str] = set()
        for e in exposes if isinstance(exposes, list) else []:
            if not isinstance(e, Mapping):
                continue
            names.add(str(e.get("name") or e.get("property") or ""))
            if e.get("type") == "light":
                for f in e.get("features") or []:
                    if isinstance(f, Mapping):
                        feats[str(f.get("name"))] = dict(f)
        onoff = False
        if not feats and model in ONOFF_PLUG_MODELS:
            st = _plug_state(exposes)
            if st is not None:
                feats, onoff = {"state": st}, True
        if feats:
            kind = "light"
        elif model in SWITCH_MODELS and "action" in names:
            kind = "switch"
        elif model in MOTION_MODELS and "occupancy" in names:
            kind = "motion"
        elif model in NO_V1_MODELS:
            kind = "ignored"
        else:
            kind = "unsupported"
        out[ieee] = Device(ieee, str(d.get("friendly_name") or ieee), model, kind, str(d.get("manufacturer") or ""),
                           str((defn or {}).get("description") or ""), feats, onoff)
    return out


def _plug_state(exposes: Any) -> dict[str, Any] | None:
    """The `state` feature of exactly one endpoint-less `switch` expose that is settable ON/OFF, else None."""
    found: list[dict[str, Any]] = []
    for e in exposes if isinstance(exposes, list) else []:
        if not isinstance(e, Mapping) or e.get("type") != "switch":
            continue
        if e.get("endpoint"):
            return None  # a multi-endpoint switch is not one plug
        for f in e.get("features") or []:
            if (isinstance(f, Mapping) and f.get("type") == "binary" and f.get("property") == "state"
                    and f.get("value_on") == "ON" and f.get("value_off") == "OFF"
                    and int(f.get("access") or 0) & 0b010):
                found.append(dict(f))
    return found[0] if len(found) == 1 else None


def _uniqueid(ieee: str, ep: str = "0b") -> str:
    h = ieee.removeprefix("0x")
    return ":".join(h[i:i + 2] for i in range(0, 16, 2)) + f"-{ep}"


def light_body(dev: Device, state: Mapping[str, Any]) -> dict[str, Any]:
    """The v1 light resource for a Z2M light (minimal: type and ct range from the exposes)."""
    f = dev.features
    if "color_xy" in f or "color_hs" in f:
        typ = "Extended color light"
    elif "color_temp" in f:
        typ = "Color temperature light"
    elif "brightness" in f:
        typ = "Dimmable light"
    else:
        typ = "On/Off plug-in unit"
    control: dict[str, Any] = {}
    ct = dev.ct_range()
    if ct is not None:
        control["ct"] = {"min": ct[0], "max": ct[1]}
    return {"state": dict(state), "type": typ, "name": dev.name[:32], "modelid": dev.model,
            "manufacturername": dev.manufacturer, "productname": dev.description,
            "capabilities": {"certified": False, "control": control}, "config": {}, "uniqueid": _uniqueid(dev.ieee),
            "swversion": ""}


def set_body(dev: Device, body: Mapping[str, Any], mirror: Mapping[str, Any]) -> dict[str, Any]:
    """v1 light body (already resolved to absolute values) -> Z2M `/set` body. Keys the device does not
    expose are dropped. `transitiontime` (ds) -> `transition` (s); absent -> 0.4 (the bridge default)."""
    out: dict[str, Any] = {}
    if "on" in body:
        out["state"] = "ON" if body["on"] else "OFF"
    if dev.onoff_only:
        return out  # no transition, brightness, colour or effect: the plug's converter takes `state` only
    if "bri" in body and "brightness" in dev.features:
        out["brightness"] = int(body["bri"])
    if "ct" in body and "color_temp" in dev.features:
        out["color_temp"] = int(body["ct"])
    if "xy" in body and "color_xy" in dev.features:
        out["color"] = {"x": float(body["xy"][0]), "y": float(body["xy"][1])}
    elif ("hue" in body or "sat" in body) and ("color_hs" in dev.features or "color_xy" in dev.features):
        # v1 hue 0..65535 -> degrees, sat 0..254 -> percent (Z2M converts hs for an xy-only bulb)
        out["color"] = {"hue": round(int(body.get("hue", 0)) * 360 / 65536, 2),
                        "saturation": round(int(body.get("sat", 0)) * 100 / 254, 2)}
    if out:
        tt = body.get("transitiontime")
        out["transition"] = 0.4 if tt is None else float(tt) / 10
    alert = body.get("alert")
    if isinstance(alert, str) and alert in _ALERT_EFFECT:
        out["effect"] = _ALERT_EFFECT[alert]
    return out


def state_from_z2m(payload: Mapping[str, Any]) -> dict[str, Any]:
    """A Z2M light state message -> the v1 state fields it carries."""
    out: dict[str, Any] = {}
    if "state" in payload:
        out["on"] = str(payload["state"]).upper() == "ON"
    if isinstance(payload.get("brightness"), (int, float)):
        out["bri"] = int(payload["brightness"])
    if isinstance(payload.get("color_temp"), (int, float)):
        out["ct"] = int(payload["color_temp"])
    c = payload.get("color")
    if isinstance(c, Mapping) and isinstance(c.get("x"), (int, float)) and isinstance(c.get("y"), (int, float)):
        out["xy"] = [round(float(c["x"]), 4), round(float(c["y"]), 4)]
    if isinstance(c, Mapping) and isinstance(c.get("hue"), (int, float)):
        # Z2M degrees / percent -> v1 0..65535 / 0..254, each half on its own (Zigbee reports them separately;
        # the caller merges with the mirror's other half). Only when the bulb reports hs; never derived from xy.
        out["hue"] = round(float(c["hue"]) * 65536 / 360) % 65536
    if isinstance(c, Mapping) and isinstance(c.get("saturation"), (int, float)):
        out["sat"] = max(0, min(254, round(float(c["saturation"]) * 254 / 100)))
    mode = payload.get("color_mode")
    if mode in ("color_temp", "xy", "hs"):
        out["colormode"] = {"color_temp": "ct", "xy": "xy", "hs": "hs"}[str(mode)]
    return out


def lightlevel_of(lux: float) -> int:
    """Hue's encoding: round(10000 * log10(lx) + 1); 0 lx -> 0."""
    return 0 if lux <= 0 else int(round(10000 * math.log10(lux) + 1))


def lightlevel_from(payload: Mapping[str, Any]) -> tuple[int, bool] | None:
    """(v1 `lightlevel`, exact) from a Z2M motion-sensor message, or None. `illuminance_raw` (the device option of
    the same name) IS the ZCL measuredValue, which is the bridge's own `lightlevel`: exact. Without it the lux value
    Z2M publishes is rounded to an integer (zhc 26.125.0 default `illuminance` precision 0), so the inverse is lossy
    (below 1 lx every reading is 0 or 1; 39.81 lx = lightlevel 16000 comes back as 16022)."""
    raw = payload.get("illuminance_raw")
    if isinstance(raw, int) and not isinstance(raw, bool) and 0 <= raw <= 0xFFFF:
        return raw, True
    lux = payload.get("illuminance")
    if isinstance(lux, (int, float)) and not isinstance(lux, bool):
        return lightlevel_of(float(lux)), False
    return None


def rotary_of(action: str, payload: Mapping[str, Any]) -> tuple[int, int | None] | None:
    """(v1 `expectedrotation`, `rotaryevent` or None = unknown) for a tap dial `dial_rotate_*` message, else None.
    zhc 26.125.0 `hue_tap_dial` publishes the step count as `action_time` (its doc string says time; the code sets
    the dial's step byte, sign folded into `action_direction`/the action name) and the device's own start/repeat as
    `action_type` step/rotate. `action_step_size` is only set by `fz.command_step` on the derived
    `brightness_step_*` action, so it is a fallback only."""
    m = _DIAL.fullmatch(action)
    if m is None:
        return None
    steps = payload.get("action_time", payload.get("action_step_size"))
    if not isinstance(steps, (int, float)) or isinstance(steps, bool) or steps < 0:
        return None
    rot = max(-32767, min(32767, int(steps) * ROTARY_SCALE * (1 if m.group(1) == "right" else -1)))
    kind = payload.get("action_type")
    return rot, {"step": 1, "rotate": 2}.get(str(kind)) if kind is not None else None
