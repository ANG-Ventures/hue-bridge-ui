"""Volatile fields: one versioned table, `VOLATILE_V1`, and `VOLATILE_V2`.

Keyed `(cls, role)`; fields are dotted paths, `*` = any subtree. Every role
shares the class base set; roles only add overlays. The `foreign_diff`
overlay is limited to physical readings and bridge-driven fields; churn on
not-ours CLIP `state.status`/`state.flag` is *recorded* by the proxy per run
and passed in as `recorded`, never assumed here.

`self_mutated()` is the single owner of "fields our own automation changes".
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from hue_bridge_ui.core.address import Address, Class, Resource, localtime_form
from hue_bridge_ui.core.ownership import ResourceView
from hue_bridge_ui.core.refs import RefKind, refs

__all__ = [
    "Role",
    "SensorOverlay",
    "VOLATILE_V1",
    "VOLATILE_V2",
    "VOLATILE_V2_VERSION",
    "VOLATILE_VERSION",
    "ignored",
    "light_fields",
    "self_mutated",
    "volatile_fields",
]

VOLATILE_VERSION = 1


class Role(StrEnum):
    revert_preflight = "revert_preflight"
    post_image = "post_image"
    foreign_diff = "foreign_diff"


@dataclass(frozen=True, slots=True)
class SensorOverlay:
    """Fields ignored for sensors whose `type` starts with `type_prefix`."""

    type_prefix: str
    fields: frozenset[str]
    reason: str


@dataclass(frozen=True, slots=True)
class VolatileEntry:
    base: frozenset[str]
    overlay: frozenset[str] = frozenset()
    sensor_overlays: tuple[SensorOverlay, ...] = ()
    recurring_starttime: bool = False  # schedules: ignore `starttime` when localtime is R/… or W…


_BASE: Mapping[Class, frozenset[str]] = {
    Class.rules: frozenset({"lasttriggered", "timestriggered"}),
    Class.sensors: frozenset({"state.lastupdated"}),
    Class.schedules: frozenset(),
    Class.scenes: frozenset({"lastupdated", "version"}),
    Class.groups: frozenset({"state.*", "action.*"}),
    Class.lights: frozenset({"state.*", "swupdate.*"}),
    Class.resourcelinks: frozenset(),
    Class.config: frozenset(),
    # streaming status is driven by whoever streams; the bridge picks the proxy node
    Class.entertainment_configuration: frozenset({"status", "active_streamer.*", "stream_proxy.*"}),
}

_ZLL_READINGS = SensorOverlay(
    "ZLL",
    frozenset(
        {
            "state.presence",
            "state.lightlevel",
            "state.dark",
            "state.daylight",
            "state.temperature",
            "state.buttonevent",
            "state.expectedrotation",
            "config.battery",
            "config.reachable",
        }
    ),
    "physical readings",
)
_DAYLIGHT = SensorOverlay("Daylight", frozenset({"state.daylight"}), "bridge-computed daylight")


def _build() -> Mapping[tuple[Class, Role], VolatileEntry]:
    table: dict[tuple[Class, Role], VolatileEntry] = {}
    for cls, base in _BASE.items():
        for role in Role:
            if role is Role.foreign_diff and cls is Class.sensors:
                table[(cls, role)] = VolatileEntry(base, sensor_overlays=(_ZLL_READINGS, _DAYLIGHT))
            elif role is Role.foreign_diff and cls is Class.schedules:
                table[(cls, role)] = VolatileEntry(base, recurring_starttime=True)
            else:
                table[(cls, role)] = VolatileEntry(base)
    return table


VOLATILE_V1: Mapping[tuple[Class, Role], VolatileEntry] = _build()

# V2 = V1 + the F2/F4 post-fire `status` of a one-shot schedule of ours (measured on a test bridge:
# `enabled` -> `disabled` after the fire / the last repeat).
# A schedule only exists in a v0.2 receipt, so applying it to every compiled one-shot is V1-compatible.
VOLATILE_V2_VERSION = 2
VOLATILE_V2: Mapping[tuple[Class, Role], VolatileEntry] = VOLATILE_V1
_ONE_SHOT_STATUS = "status"


def volatile_fields(resource: Resource, role: Role,
                    recorded: Iterable[tuple[Address, str]] = ()) -> frozenset[str]:
    """Fields to ignore for this resource under `role`.

    `recorded` = `(address, field)` pairs the recording proxy saw a foreign
    principal write in this run (foreign_diff only).
    """
    entry = VOLATILE_V1[(resource.cls, role)]
    out = set(entry.base) | set(entry.overlay)
    stype = resource.body.get("type")
    if isinstance(stype, str):
        for ov in entry.sensor_overlays:
            if stype.startswith(ov.type_prefix):
                out |= ov.fields
    if resource.cls is Class.schedules and role is not Role.foreign_diff:
        form = localtime_form(resource.body.get("localtime"))
        if form is not None and form.one_shot:
            out.add(_ONE_SHOT_STATUS)
    if entry.recurring_starttime:
        lt = resource.body.get("localtime")
        if isinstance(lt, str) and (lt.startswith("R/") or lt.startswith("W")):
            out.add("starttime")
    if role is Role.foreign_diff:
        me = resource.address
        out |= {f for (a, f) in recorded if a.resource == me}
    return frozenset(out)


def ignored(path: str, fields: Iterable[str]) -> bool:
    """Does dotted `path` fall under any of `fields` (exact, or `prefix.*`)?"""
    for f in fields:
        if f == path:
            return True
        if f.endswith(".*") and (path == f[:-2] or path.startswith(f[:-1])):
            return True
    return False


def _get(view: ResourceView | None, cls: Class, id_: str) -> Resource | None:
    if view is None or id_.startswith("$ref:"):
        return None
    return view.get(Address(cls, id_))


def _ids(value: Any) -> list[str]:
    return [x for x in value if isinstance(x, str)] if isinstance(value, list) else []


def _lights_of(view: ResourceView | None, cls: Class, id_: str) -> list[str]:
    res = _get(view, cls, id_)
    return _ids(res.body.get("lights")) if res is not None else []


# A light's colour is one unit: writing any colour attribute moves colormode and re-derives the rest.
_COLOUR = ("ct", "xy", "hue", "sat", "ct_inc", "hue_inc", "sat_inc", "xy_inc")


def light_fields(body: Mapping[str, Any]) -> frozenset[str]:
    """The `state.*` fields a light-state / group-action body writes on each light it reaches."""
    out = {f"state.{k}" for k in ("on", "bri") if k in body}
    if "bri_inc" in body:
        out.add("state.bri")
    if any(k in body for k in _COLOUR):
        out |= {"state.colormode", "state.ct", "state.xy", "state.hue", "state.sat"}
    return frozenset(out)


def self_mutated(receipt_resources: Iterable[Resource],
                 view: ResourceView | None = None) -> frozenset[tuple[Address, str]]:
    """`(resource address, field)` our own automation mutates, derived from its refs.

    - `PUT sensors/N/state {status|flag}` → that sensor's `state.status`/`state.flag`
    - `PUT sensors/N/config {on}` → that sensor's `config.on` and `state.status`/`state.flag`
      (a disabled CLIP sensor reports its state as null; measured on a test bridge, 2026-10-31)
    - `PUT groups/N/action` → group `action.*` + `state.*`, member lights: the fields the
      body writes (`light_fields`)
    - `PUT lights/N/state` → that light's written fields (`light_fields`;:
      a rule driving bri must not exempt the light's colour from revert pre-flight)
    - `storelightstate` on a scene → that scene's `lightstates.*`
    - scene recall (`body.scene`) → the scene's lights `state.*`
    Member-light expansion needs `view` (the live bridge); without it only the
    directly addressed resources are returned.
    """
    out: set[tuple[Address, str]] = set()
    for res in receipt_resources:
        bodies: dict[str, Mapping[str, Any]] = {}
        if res.cls is Class.rules:
            for i, a in enumerate(res.body.get("actions") or []):
                if isinstance(a, Mapping) and isinstance(a.get("body"), Mapping):
                    bodies[f"actions[{i}].address"] = a["body"]
        elif res.cls is Class.schedules:
            cmd = res.body.get("command")
            if isinstance(cmd, Mapping) and isinstance(cmd.get("body"), Mapping):
                bodies["command.address"] = cmd["body"]
        else:
            continue
        for ref in refs(res):
            if ref.kind is RefKind.body_scene:
                for lid in _lights_of(view, Class.scenes, ref.addr.id):
                    out.add((Address(Class.lights, lid), "state.*"))
                continue
            if ref.kind is not RefKind.target:
                continue
            body = bodies.get(ref.where, {})
            tgt = ref.addr.resource
            match (ref.addr.cls, ref.addr.subpath):
                case (Class.sensors, ("state",)):
                    for k in ("status", "flag"):
                        if k in body:
                            out.add((tgt, f"state.{k}"))
                case (Class.sensors, ("config",)):
                    if "on" in body:
                        # a disabled CLIP sensor reports its state value as null (measured on a test bridge)
                        out |= {(tgt, "config.on"), (tgt, "state.status"), (tgt, "state.flag")}
                case (Class.groups, ("action",)):
                    out.add((tgt, "action.*"))
                    out.add((tgt, "state.*"))
                    member = light_fields(body) if "scene" not in body else frozenset({"state.*"})
                    for lid in _lights_of(view, Class.groups, ref.addr.id):
                        out |= {(Address(Class.lights, lid), f) for f in member}
                case (Class.lights, ("state",)):
                    out |= {(tgt, f) for f in light_fields(body)}
                case (Class.scenes, ()):
                    if "storelightstate" in body:
                        out.add((tgt, "lightstates.*"))
                case _:
                    pass
    return frozenset(out)
