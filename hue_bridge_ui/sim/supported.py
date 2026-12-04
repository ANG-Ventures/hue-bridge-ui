"""Certifier contract: only these bridge constructs are modelled and observable.

The engine can serve calibration callers outside this subset; that is not certification.
Transitions are observed as per-attribute write metadata, not interpolated light output.
"""
from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import datetime
from typing import Any, NoReturn

RESOURCE_CLASSES = frozenset({"lights", "groups", "scenes", "sensors", "config"})
LIGHT_ACTION_KEYS = frozenset({"on", "bri", "bri_inc", "ct", "ct_inc", "xy", "hue", "sat", "alert", "transitiontime"})
SCENE_LIGHTSTATE_KEYS = frozenset({"on", "bri", "ct", "xy", "hue", "sat", "transitiontime"})
OBSERVED_LIGHT_KEYS = frozenset({"on", "bri", "ct", "xy", "hue", "sat", "colormode", "alert", "transitions"})
CONDITION_OPERATORS = frozenset({"eq", "gt", "lt", "dx", "ddx", "stable", "in"})
SENSOR_FIELDS = {
    "ZLLSwitch": frozenset({"buttonevent", "lastupdated"}),
    "ZLLRelativeRotary": frozenset({"rotaryevent", "expectedrotation", "lastupdated"}),
    "CLIPGenericStatus": frozenset({"status", "lastupdated"}),
    "CLIPGenericFlag": frozenset({"flag", "lastupdated"}),
    "CLIPLightLevel": frozenset({"lightlevel", "dark", "daylight", "lastupdated"}),
    "CLIPPresence": frozenset({"presence", "lastupdated"}),
}
# switches without a native hold (no x001/x003): the alphabet never traces a hold on them
NO_NATIVE_HOLD = frozenset({"ZGPSwitch"})
SENSOR_ACTION_KEYS = {"CLIPGenericStatus": frozenset({"status"}), "CLIPGenericFlag": frozenset({"flag"})}
TIMER_FORM = r"PT\d{2}:\d{2}:\d{2}"
WINDOW_FORM = r"(?:W\d{1,3}/)?T\d{2}:\d{2}:\d{2}/T\d{2}:\d{2}:\d{2}"
DEFAULT_TRANSITION = 4  # Hue v1 deciseconds when omitted
ACTION_METHOD = "PUT"  # the only rule action method modelled (a literal, not a request this module sends)


class Unproven(ValueError):
    """The sampled worlds cannot establish equivalence."""


def _unsupported(what: str) -> NoReturn:
    raise Unproven(f"unsupported:{what}")


def sensor_type(sid: str, typ: Any) -> str:
    """The sensor's type, refused when outside the subset; a switch without native hold names its type."""
    if typ in NO_NATIVE_HOLD:
        _unsupported(f"switch_type:{typ}")
    if typ not in SENSOR_FIELDS:
        _unsupported(f"sensor:{sid}:{typ}")
    return str(typ)


def bound_switches(world: Mapping[str, Any], switches: Mapping[str, str]) -> None:
    """Any input the cluster binds is checked too, not only the ones a condition names."""
    for sid in switches:
        typ = ((world.get("sensors") or {}).get(sid) or {}).get("type")
        if typ in NO_NATIVE_HOLD:
            _unsupported(f"switch_type:{typ}")


SPENT_ORIGIN = -1e7  # seconds before t0: older than any `PThh:mm:ss` timer, so every snapshot timer starts spent


def timer_seconds(value: str) -> int:
    h, m, s = value.removeprefix("PT").split(":")
    return int(h) * 3600 + int(m) * 60 + int(s)


def quiescent(world: Mapping[str, Any], *programs: tuple[Mapping[str, Mapping[str, Any]],
                                                          Mapping[str, Mapping[str, Any]]]) -> None:
    """A snapshot carries no per-attribute change history (`lastupdated` also bumps on a same-value write), so a
    cluster is certifiable only when no timer of either program can be in flight: every sensor a `ddx`/`stable`
    reads last updated longer ago than the longest timer. Run after `validate` (origins and clock pair known).
    Each program is judged against its own world+sensor map; a sensor both maps carry takes the most recent stamp.
    A timed rule whose writes reach, directly or through the same-instant cascade of untimed rules, a sensor any
    timed condition reads is a chain whose cumulative deadlines the window samples do not cover, so it refuses."""
    timed: set[str] = set()
    longest = 0
    for rules, _ in programs:
        for rule in rules.values():
            for cond in rule.get("conditions") or []:
                if cond.get("operator") in ("ddx", "stable"):
                    timed.add(str(cond.get("address", "")).strip("/").split("/")[1])
                    longest = max(longest, timer_seconds(str(cond.get("value"))))
    if not timed:
        return
    for rules, _ in programs:
        # Closure over the same-instant cascade: start from what timed rules write; any rule whose condition reads a
        # reached resource adds its own writes. A light or group write reaches every light/group condition.
        reached: set[tuple[str, str]] = set()
        pending: dict[str, Mapping[str, Any]] = {}
        for rid, rule in rules.items():
            if any(c.get("operator") in ("ddx", "stable") for c in rule.get("conditions") or []):
                reached |= {_resource(a) for a in rule.get("actions") or []}
            else:
                pending[rid] = rule
        grew = True
        while grew:
            grew = False
            for rid, rule in list(pending.items()):
                if any(_reads(c, reached) for c in rule.get("conditions") or []):
                    del pending[rid]
                    reached |= {_resource(a) for a in rule.get("actions") or []}
                    grew = True
        if any(cls == "sensors" and sid in timed for cls, sid in reached):
            raise Unproven("timer_chain")
    read = read_utc(world.get("config") or {})
    maps = [{**(world.get("sensors") or {}), **sensors} for _, sensors in programs]
    for sid in sorted(timed):
        try:
            stamp = max(datetime.fromisoformat(m[sid]["state"]["lastupdated"]) for m in maps if sid in m)
        except (KeyError, TypeError, ValueError):
            raise Unproven("timer_origin") from None
        if read is None or (read - stamp).total_seconds() <= longest:
            raise Unproven(f"timer_in_flight:{sid}")


def _resource(entry: Mapping[str, Any]) -> tuple[str, str]:
    parts = str(entry.get("address", "")).strip("/").split("/")
    return parts[0], parts[1] if len(parts) > 1 else ""


def _reads(cond: Mapping[str, Any], reached: set[tuple[str, str]]) -> bool:
    cls, rid = _resource(cond)
    if cls in ("lights", "groups"):
        return any(c in ("lights", "groups") for c, _ in reached)
    return cls == "sensors" and (cls, rid) in reached


def read_utc(config: Mapping[str, Any]) -> datetime | None:
    """The bridge's read instant in UTC, only when it reported both `config.UTC` and `config.localtime`."""
    try:
        datetime.fromisoformat(str(config["localtime"]))
        return datetime.fromisoformat(str(config["UTC"]))
    except (KeyError, TypeError, ValueError):
        return None


def validate(world: Mapping[str, Any], rules: Mapping[str, Mapping[str, Any]],
             sensors: Mapping[str, Mapping[str, Any]]) -> None:
    """Check both programs before slicing, normalising status or running any input."""
    available = {**(world.get("sensors") or {}), **sensors}
    for sid, sensor in sensors.items():
        sensor_type(sid, sensor.get("type"))
    for rule in rules.values():
        for cond in rule.get("conditions") or []:
            op = cond.get("operator")
            if op not in CONDITION_OPERATORS:
                _unsupported(f"operator:{op}")
            address = str(cond.get("address", ""))
            parts = address.strip("/").split("/")
            if parts[0] not in RESOURCE_CLASSES:
                _unsupported(f"resource:{parts[0]}")
            if address == "/config/localtime":
                value = str(cond.get("value", ""))
                if op != "in" or re.fullmatch(WINDOW_FORM, value) is None:
                    _unsupported(f"window:{value}")
                chunks = value.split("/")
                if chunks[0].startswith("W") and not 1 <= int(chunks.pop(0)[1:]) <= 127:
                    _unsupported(f"window:{value}")
                try:
                    for chunk in chunks:
                        datetime.strptime(chunk, "T%H:%M:%S")
                except ValueError:
                    _unsupported(f"window:{value}")
                continue
            if len(parts) != 4 or parts[2] not in ("state", "config") or op == "in":
                _unsupported(f"condition:{address}")
            cls, sid, sub, key = parts
            if cls == "sensors":
                sensor = available.get(sid) or {}
                known = sensor_type(sid, sensor.get("type"))
                fields = SENSOR_FIELDS[known] if sub == "state" else frozenset({"on"})
            elif cls == "groups" and sub == "state":
                fields = frozenset({"any_on", "all_on"})
            elif cls == "lights" and sub == "state":
                fields = OBSERVED_LIGHT_KEYS - {"transitions"}
            else:
                _unsupported(f"condition:{address}")
                continue
            if key not in fields:
                _unsupported(f"condition:{address}")
            if op in ("ddx", "stable"):
                value = str(cond.get("value", ""))
                if re.fullmatch(TIMER_FORM, value) is None or any(int(x) > 59 for x in value[2:].split(":")[1:]):
                    _unsupported(f"timer:{value}")
                # `state.lastupdated` does not cover config changes: a config timer has no knowable origin.
                if sub == "config":
                    raise Unproven("timer_origin:config")
                # Group/light snapshots have no per-attribute timer origins.
                if cls != "sensors":
                    raise Unproven("timer_origin")
                try:
                    datetime.fromisoformat(sensor["state"]["lastupdated"])
                except (KeyError, TypeError, ValueError):
                    raise Unproven("timer_origin") from None
                # `lastupdated` is UTC and `localtime` bridge-local: a timer age needs the bridge's pair
                if read_utc(world.get("config") or {}) is None:
                    raise Unproven("clock_tz")
        for action in rule.get("actions") or []:
            address = str(action.get("address", ""))
            parts = address.strip("/").split("/")
            if parts[0] not in RESOURCE_CLASSES:
                _unsupported(f"resource:{parts[0]}")
            if action.get("method", ACTION_METHOD) != ACTION_METHOD or len(parts) != 3:
                _unsupported(f"action:{address}")
            cls, sid, sub = parts
            body = action.get("body") or {}
            if (cls, sub) in (("lights", "state"), ("groups", "action")):
                keys = LIGHT_ACTION_KEYS | ({"scene"} if cls == "groups" else set())
                if "scene" in body and set(body) != {"scene"}:
                    _unsupported("action:scene_combination")
            elif cls == "sensors":
                typ = (available.get(sid) or {}).get("type")
                if sub == "config" and typ in SENSOR_ACTION_KEYS:
                    keys = frozenset({"on"})
                elif sub == "state" and typ in SENSOR_ACTION_KEYS:
                    keys = SENSOR_ACTION_KEYS[typ]
                else:
                    _unsupported(f"action:{address}")
                    continue
            else:
                _unsupported(f"action:{address}")
                continue
            for key in body:
                if key not in keys:
                    _unsupported(f"action:{key}")
            if "scene" in body:
                scene = (world.get("scenes") or {}).get(str(body["scene"]))
                if scene is None:
                    _unsupported(f"scene:{body['scene']}")
                for state in (scene.get("lightstates") or {}).values():
                    for key in state:
                        if key not in SCENE_LIGHTSTATE_KEYS:
                            _unsupported(f"scene_field:{key}")
