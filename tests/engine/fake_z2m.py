"""Fake Zigbee2MQTT for the engine's offline floor, grown from an earlier spike's fake.

`FakeBroker` implements the engine's `Transport` (the subset of a paho client it uses) in-process and
carries a Z2M model: `bridge/devices` / `bridge/groups` / `bridge/info` retained, `bridge/state`
online/offline with last will, per-device state, `/set` -> merged state echo (ct clamped to the
device's range; `brightness` on an off bulb leaves it off), `/get` answers for lights only.

Retain is per device and defaults to Z2M's real default (`retain: false`); `BENCH_PROFILE` (lights
retained, accessories not) is the named fixture of the bench pins. Fault hooks: `drop_connection()`,
`reconnect()`, `z2m_restart()`, `retained_replay()`, `redeliver(dup=True)`, `persistent_session_queue()`,
`late_echo(s)`, `clamp_echo()`, `refuse_set(device)`, `no_get(device)`, `group_membership(change)`.
Every frame is logged in `frames`.
"""

from __future__ import annotations

import json
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from hue_bridge_ui.engine.mqtt import Message

BASE = "zigbee2mqtt"

LIGHT_FEATURES = [
    {"type": "binary", "name": "state", "property": "state", "access": 7, "value_on": "ON", "value_off": "OFF"},
    {"type": "numeric", "name": "brightness", "property": "brightness", "access": 7, "value_min": 0, "value_max": 254},
    {"type": "numeric", "name": "color_temp", "property": "color_temp", "access": 7, "unit": "mired",
     "value_min": 153, "value_max": 500},
    {"type": "composite", "name": "color_xy", "property": "color", "access": 7, "features": [
        {"type": "numeric", "name": "x", "property": "x", "access": 7},
        {"type": "numeric", "name": "y", "property": "y", "access": 7}]},
]
SWITCH_EXPOSES = [{"type": "enum", "name": "action", "property": "action", "access": 1,
                   "values": ["on_press", "on_press_release", "on_hold", "on_hold_release", "off_press",
                              "off_press_release", "up_press", "up_press_release", "down_press",
                              "down_press_release", "recall_0", "recall_1"]},
                  {"type": "numeric", "name": "battery", "property": "battery", "access": 1}]
MOTION_EXPOSES = [{"type": "binary", "name": "occupancy", "property": "occupancy", "access": 1},
                  {"type": "numeric", "name": "illuminance", "property": "illuminance", "access": 1},
                  {"type": "numeric", "name": "temperature", "property": "temperature", "access": 1}]
# A Hue smart plug as zigbee-herdsman-converters 26.125.0 (pinned by Zigbee2MQTT 2.14.3) defines LOM002/LOM004/
# LOM010 (model 9290022407, `philips.m.onOff()` + `m.identify()`): `e.switch()` + `power_on_behavior` + identify.
PLUG_EXPOSES = [
    {"type": "switch", "features": [{"type": "binary", "name": "state", "label": "State", "property": "state",
                                     "access": 7, "value_on": "ON", "value_off": "OFF", "value_toggle": "TOGGLE",
                                     "description": "On/off state of the switch"}]},
    {"type": "enum", "name": "power_on_behavior", "property": "power_on_behavior", "access": 7,
     "values": ["off", "on", "toggle", "previous"]},
    {"type": "enum", "name": "identify", "property": "identify", "access": 2, "values": ["identify"]},
    {"type": "numeric", "name": "linkquality", "property": "linkquality", "access": 1}]
PLUG_KEYS = frozenset({"state", "power_on_behavior", "identify"})  # what the plug's toZigbee converters take
# an unrelated single-relay switch (e.g. a third-party in-wall relay): the same `switch` expose shape
RELAY_EXPOSES = [PLUG_EXPOSES[0], PLUG_EXPOSES[1], PLUG_EXPOSES[3]]


def _enum(name: str, values: list[str], access: int = 1) -> dict[str, Any]:
    return {"type": "enum", "name": name, "property": name, "access": access, "values": values}


def _num(name: str, access: int = 1) -> dict[str, Any]:
    return {"type": "numeric", "name": name, "property": name, "access": access}


def _bin(name: str, access: int = 1) -> dict[str, Any]:
    return {"type": "binary", "name": name, "property": name, "access": access, "value_on": True, "value_off": False}


def _gestures(*buttons: str) -> list[str]:
    return [f"{b}_{g}" for b in buttons for g in ("press", "hold", "press_release", "hold_release")]


# The owned accessory models as zigbee-herdsman-converters 26.125.0 (pinned by Zigbee2MQTT 2.14.3) defines them,
# transcribed from dist/devices/philips.js (the `e.action([...])` enums, same value sets, checked against the
# package) and its fromZigbee
# converters (`hue_dimmer_switch`, `hue_wall_switch`, `hue_tap_dial`, `fz.command_step`/`command_toggle`/
# `command_move`/`command_stop`/`command_recall`, `fz.occupancy`/`temperature`, `m.illuminance()`, `m.contact()`).
# Catalogue facts, not paired devices.
CONVERTER_ACTIONS: dict[str, list[str]] = {
    "RWL022": [*_gestures("on", "off", "up", "down"), "recall_0", "recall_1"],
    "RDM001": [*_gestures("left", "right"), "toggle", "brightness_move_up", "brightness_move_down", "brightness_stop"],
    "RDM002": [*_gestures("button_1", "button_2", "button_3", "button_4"),
               *(f"dial_rotate_{d}_{s}" for d in ("left", "right") for s in ("step", "slow", "fast")),
               "brightness_step_up", "brightness_step_down"],
}
CONVERTER_ACTIONS["RDM004"] = CONVERTER_ACTIONS["RDM001"]  # zigbeeModel ["RDM001", "9290030171", "RDM004"]
_SML = [_num("temperature", 5), _bin("occupancy", 1), _num("battery", 5),
        _enum("motion_sensitivity", ["low", "medium", "high", "very_high", "max"], 7), _bin("led_indication", 7),
        _num("occupancy_timeout", 7), _num("illuminance", 5)]
ACCESSORY_EXPOSES: dict[str, list[dict[str, Any]]] = {
    "RWL022": [_num("battery", 5), _enum("action", CONVERTER_ACTIONS["RWL022"])],
    "RDM001": [_num("battery", 5), _enum("action", CONVERTER_ACTIONS["RDM001"]),
               _enum("device_mode", ["single_rocker", "single_push_button", "dual_rocker", "dual_push_button"], 7)],
    "RDM002": [_num("battery", 5), _enum("action", CONVERTER_ACTIONS["RDM002"]),
               _enum("action_direction", ["right", "left"]), _enum("action_type", ["step", "rotate"]),
               _num("action_time"), _num("brightness"), _num("action_step_size")],
    "SML003": _SML, "SML004": _SML,
    "SOC001": [_bin("contact", 5), _bin("tamper", 5), _num("contact_last_changed", 5),
               _num("tamper_last_changed", 5), _num("battery", 5)],
}
ACCESSORY_EXPOSES["RDM004"] = ACCESSORY_EXPOSES["RDM001"]


def device(name: str, ieee: str, model: str, kind: str) -> dict[str, Any]:
    exposes: list[Any] = ([{"type": "light", "features": LIGHT_FEATURES}] if kind == "light" else
                          PLUG_EXPOSES if kind == "plug" else RELAY_EXPOSES if kind == "relay" else
                          ACCESSORY_EXPOSES[model] if kind == "accessory" else
                          SWITCH_EXPOSES if kind == "switch" else MOTION_EXPOSES)
    return {"friendly_name": name, "ieee_address": ieee, "model_id": model, "manufacturer": "Signify Netherlands B.V.",
            "type": "Router" if kind in ("light", "plug", "relay") else "EndDevice", "supported": True, "interview_completed": True,
            "definition": {"model": model, "vendor": "Philips", "description": f"fake {model}",
                           "exposes": json.loads(json.dumps(exposes))}}  # a copy: tests may edit one device


# the spike's room (Back bridge group 84) + light 8's bulb (the goldens' light), a dimmer and a motion sensor
LIGHT8 = "0x0017880100000008"
DIMMER = "0x00178801000b78fe"
MOTION = "0x0017880100005ab1"
DEFAULT_DEVICES = [
    device("Sam's Closet Light", LIGHT8, "LCA003", "light"),
    device("Fan Light 1", "0x0017880108aaaa01", "LCE001", "light"),
    device("Sam's Room Dimmer", DIMMER, "RWL022", "switch"),
    device("Sam's Room Motion", MOTION, "SML003", "motion"),
]
DEFAULT_GROUPS = [{"friendly_name": "Sam's Closet", "id": 82, "members": [{"ieee_address": LIGHT8, "endpoint": 11}]}]
Z2M_DEFAULT_PROFILE = "z2m-default"  # every device retain: false
BENCH_PROFILE = "bench"  # lights retained, accessories not (the bench pins)


@dataclass
class FakeBroker:
    devices: list[dict[str, Any]] = field(default_factory=lambda: json.loads(json.dumps(DEFAULT_DEVICES)))
    groups: list[dict[str, Any]] = field(default_factory=lambda: json.loads(json.dumps(DEFAULT_GROUPS)))
    profile: str = BENCH_PROFILE
    frames: list[tuple[str, str, Any]] = field(default_factory=list)  # (dir, topic, payload)
    state: dict[str, dict[str, Any]] = field(default_factory=dict)
    connected: bool = False
    online: bool = True
    connects: int = 0
    refuse: set[str] = field(default_factory=set)
    no_get: set[str] = field(default_factory=set)
    clamp: tuple[int, int] | None = None
    late: float | None = None
    queued_while_down: list[Message] = field(default_factory=list)
    deferred: list[tuple[float, Message]] = field(default_factory=list)
    now: Callable[[], float] = field(default=lambda: 0.0)
    unconverted: list[tuple[str, str]] = field(default_factory=list)  # (ieee, key) Z2M has no converter for
    acc_state: dict[str, dict[str, Any]] = field(default_factory=dict)  # accessory ieee -> Z2M's cached state
    _on_message: Callable[[Message], None] | None = None
    _on_state: Callable[[bool], None] | None = None

    def __post_init__(self) -> None:
        for d in self.devices:
            if d["ieee_address"] in self.state:
                continue
            if self._kind(d) == "light":
                self.state[d["ieee_address"]] = {"state": "OFF", "brightness": 100, "color_temp": 366,
                                                 "color_mode": "color_temp", "linkquality": 120}
            elif self._kind(d) == "onoff":
                self.state[d["ieee_address"]] = {"state": "OFF", "power_on_behavior": "previous", "linkquality": 120}

    # ------------------------------------------------------------------ model
    @staticmethod
    def _kind(d: dict[str, Any]) -> str:
        ex = d["definition"]["exposes"]
        if ex and ex[0].get("type") == "light":
            return "light"
        return "onoff" if ex and ex[0].get("type") == "switch" else "accessory"

    def _retained(self, ieee: str) -> bool:
        if self.profile == Z2M_DEFAULT_PROFILE:
            return False
        d = next((x for x in self.devices if x["ieee_address"] == ieee), None)
        return d is not None and self._kind(d) in ("light", "onoff")

    def _deliver(self, topic: str, payload: Any, *, retain: bool = False, dup: bool = False, qos: int = 0) -> None:
        raw = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
        m = Message(f"{BASE}/{topic}", raw, retain, dup, qos)
        self.frames.append(("out", m.topic, payload))
        if not self.connected or self._on_message is None:
            self.queued_while_down.append(m)
            return
        self._on_message(m)

    # ------------------------------------------------------------------ Transport
    def connect(self, on_message: Callable[[Message], None], on_state: Callable[[bool], None]) -> None:
        self._on_message, self._on_state = on_message, on_state
        self.reconnect()

    def reconnect(self) -> None:
        """A clean session: the broker queues nothing across a disconnect; retained topics replay."""
        self.connects += 1
        self.connected = True
        self.queued_while_down.clear()  # clean_session=True: nothing queued is ever delivered
        assert self._on_state is not None
        self._on_state(True)
        self._retained_set()

    def _retained_set(self) -> None:
        self._deliver("bridge/state", {"state": "online" if self.online else "offline"}, retain=True)
        if not self.online:
            return
        self._deliver("bridge/info", {"version": "2.1.0", "config": {"advanced": {"output": "json",
                                                                                 "legacy_api": False}}}, retain=True)
        self._deliver("bridge/devices", self.devices, retain=True)
        self._deliver("bridge/groups", self.groups, retain=True)
        for ieee, st in self.state.items():
            if self._retained(ieee):
                self._deliver(ieee, st, retain=True)

    def publish(self, topic: str, payload: bytes) -> bool:
        if not self.connected:
            return False
        body = json.loads(payload)
        self.frames.append(("in", topic, body))
        parts = topic.split("/")
        if len(parts) != 3 or parts[0] != BASE or not self.online:
            return True
        ieee, verb = parts[1], parts[2]
        if ieee not in self.state:
            return True
        if verb == "get":
            if ieee not in self.no_get:
                self._deliver(ieee, self.state[ieee], retain=False)
            return True
        if ieee in self.refuse:
            return True  # the bulb did not take the write: no echo
        st = self.state[ieee]
        d = next((x for x in self.devices if x["ieee_address"] == ieee), None)
        if d is not None and self._kind(d) == "onoff":
            self.unconverted += [(ieee, k) for k in body if k not in PLUG_KEYS]  # Z2M: "No converter available"
            body = {k: v for k, v in body.items() if k in PLUG_KEYS}
        if "state" in body:
            st["state"] = body["state"]
        if "brightness" in body:  # stored, but never turns an off bulb on
            st["brightness"] = body["brightness"]
        if "color_temp" in body:
            lo, hi = self.clamp or (153, 500)
            st["color_temp"] = max(lo, min(hi, int(body["color_temp"])))
            st["color_mode"] = "color_temp"
        if "color" in body:
            st["color"] = body["color"]
            st["color_mode"] = "xy"
        echo = json.loads(json.dumps(st))
        if self.late is not None:
            self.deferred.append((self.now() + self.late, Message(f"{BASE}/{ieee}", json.dumps(echo).encode(), False)))
        else:
            self._deliver(ieee, echo, retain=False)  # a live publish reaches a subscriber with RETAIN clear
        return True

    def close(self) -> None:
        self.connected = False

    # ------------------------------------------------------------------ fault hooks + stimuli
    def flush_deferred(self) -> None:
        due = [m for t, m in self.deferred if t <= self.now()]
        self.deferred = [(t, m) for t, m in self.deferred if t > self.now()]
        for m in due:
            self.frames.append(("out", m.topic, json.loads(m.payload)))
            if self.connected and self._on_message is not None:
                self._on_message(m)

    def drop_connection(self) -> None:
        self.connected = False
        if self._on_state is not None:
            self._on_state(False)

    def z2m_restart(self) -> None:
        """Z2M goes offline (its last will) and comes back: devices and retained state replay."""
        self.online = False
        self._deliver("bridge/state", {"state": "offline"}, retain=True)
        self.online = True
        self._retained_set()

    def z2m_offline(self) -> None:
        self.online = False
        self._deliver("bridge/state", {"state": "offline"}, retain=True)

    def z2m_online(self) -> None:
        self.online = True
        self._retained_set()

    def retained_replay(self) -> None:
        self._retained_set()

    def press(self, ieee: str, action: str, *, retain: bool = False) -> None:
        self._deliver(ieee, {"action": action, "battery": 90, "linkquality": 80}, retain=retain)

    def redeliver(self, ieee: str, action: str, *, dup: bool = True) -> None:
        """A QoS 1 redelivery of the same frame with the DUP flag."""
        self._deliver(ieee, {"action": action, "battery": 90, "linkquality": 80}, dup=dup, qos=1)

    def motion(self, ieee: str, occupancy: bool | None = None, illuminance: float | None = None) -> None:
        p: dict[str, Any] = {"linkquality": 80}
        if occupancy is not None:
            p["occupancy"] = occupancy
        if illuminance is not None:
            p["illuminance"] = illuminance
        self._deliver(ieee, p)

    def report(self, ieee: str, *, retain: bool = False, dup: bool = False, qos: int = 0, **fields: Any) -> None:
        """A device report the way Z2M publishes it with `cache_state: true` (its default): the whole cached state
        of the device merged with what this report carried. `action` is never cached (it is an event)."""
        cache = self.acc_state.setdefault(ieee, {})
        cache.update({k: v for k, v in fields.items() if k != "action"})
        self._deliver(ieee, {**cache, **({"action": fields["action"]} if "action" in fields else {})},
                      retain=retain, dup=dup, qos=qos)

    def wall_switch(self, ieee: str, **st: Any) -> None:
        """A user at a wall switch: the bulb reports a state the engine did not ask for."""
        self.state[ieee].update(st)
        self._deliver(ieee, self.state[ieee], retain=False)

    def persistent_session_queue(self) -> list[Message]:
        """What a persistent session WOULD have queued: the engine connects clean, so never delivered."""
        return list(self.queued_while_down)

    def group_membership(self, gid: int, members: list[str]) -> None:
        for g in self.groups:
            if g["id"] == gid:
                g["members"] = [{"ieee_address": m, "endpoint": 11} for m in members]
        self._deliver("bridge/groups", self.groups, retain=True)

    def delete_group(self, gid: int) -> None:
        self.groups = [g for g in self.groups if g["id"] != gid]
        self._deliver("bridge/groups", self.groups, retain=True)
