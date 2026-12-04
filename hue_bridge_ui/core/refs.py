"""References between bridge resources.

`refs()` parses every shape seen in the wild (rules, schedules, resourcelinks,
scenes, groups) and raises `RefsError` on anything else; it never guesses.
a v2 `entertainment_configuration` targets each member light
(`light_services[]`, each carrying the `id_v1` the client resolved from its `rid`;
a member without one raises). `V2_WRITES` is the whole v2 write allowlist.
The compiled-shape and method/body allowlists are data here; schedule and
resourcelink *authoring* shapes are deliberately absent.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

from hue_bridge_ui.core.address import REF_PREFIX, Address, AddressError, Class, Resource, localtime_form, parse
from hue_bridge_ui.core.ownership import OUR_SCHEDULE_LABELS, Ownership, OwnershipContext, classify

__all__ = [
    "COMPILED_ACTIONS",
    "COMPILED_CONDITIONS",
    "COMPILED_METHODS",
    "KEY_SHAPE",
    "LocatedCommand",
    "OUR_SCHEDULE_LABELS",
    "V2_ACTIONS",
    "V2_WRITES",
    "check_v2_write",
    "Ref",
    "RefKind",
    "RefsError",
    "SCHEDULE_CREATE_KEYS",
    "UNBOUNDED_FORMS",
    "Violation",
    "check_compiled",
    "check_compiled_schedule",
    "check_targets",
    "embed_violations",
    "refs",
    "rekeyed_only",
    "reverse_refs",
    "schedule_command_locator",
]


class RefKind(StrEnum):
    trigger = "trigger"
    target = "target"
    link = "link"
    body_scene = "body_scene"
    body_group_sensor = "body_group_sensor"


@dataclass(frozen=True, slots=True)
class Ref:
    addr: Address
    kind: RefKind
    where: str


class RefsError(ValueError):
    def __init__(self, resource: Resource, where: str, reason: str) -> None:
        super().__init__(f"{resource.cls}/{resource.id} {where}: {reason}")
        self.where = where
        self.reason = reason


# --- shapes seen in the wild; refs() accepts exactly these ------------------------

_WILD_SENSOR_STATE_FIELDS = frozenset(
    {"status", "flag", "lastupdated", "buttonevent", "presence", "dark", "daylight", "expectedrotation"}
)
# (cls, subpath) -> accepted condition fields (last segment), as data.
_WILD_CONDITIONS: Mapping[Class, Mapping[tuple[str, ...], frozenset[str]]] = {
    Class.sensors: {("state",): _WILD_SENSOR_STATE_FIELDS},
    Class.groups: {("state",): frozenset({"any_on"})},
}
# (cls, subpath) for v1 rule/schedule actions; schedules/N and scenes/<id> are read-only shapes.
_WILD_ACTIONS: frozenset[tuple[Class, tuple[str, ...]]] = frozenset(
    {
        (Class.groups, ("action",)),
        (Class.lights, ("state",)),
        (Class.sensors, ("state",)),
        (Class.sensors, ("config",)),
        (Class.schedules, ()),
        (Class.scenes, ()),
    }
)
_LINKABLE: frozenset[Class] = frozenset(
    {Class.lights, Class.groups, Class.scenes, Class.rules, Class.schedules, Class.sensors}
)

# --- compiled (v0.1) allowlists, enforced by the compiler and BridgeWriter -----------------

COMPILED_METHODS: frozenset[str] = frozenset({"PUT"})
COMPILED_CONDITIONS: Mapping[Class, Mapping[tuple[str, ...], frozenset[str]]] = {
    Class.sensors: {("state",): _WILD_SENSOR_STATE_FIELDS},
    Class.groups: {("state",): frozenset({"any_on"})},
    Class.config: {(): frozenset({"localtime"})},
}
_LIGHT_KEYS = frozenset({"on", "bri", "bri_inc", "ct", "ct_inc", "xy", "hue", "sat", "transitiontime", "alert"})
COMPILED_ACTIONS: Mapping[tuple[Class, tuple[str, ...]], frozenset[str]] = {
    (Class.groups, ("action",)): _LIGHT_KEYS | {"scene"},
    (Class.lights, ("state",)): _LIGHT_KEYS,
    (Class.sensors, ("state",)): frozenset({"status", "flag"}),
    (Class.sensors, ("config",)): frozenset({"on"}),
}
# --- v2: the four v2 writes, nothing else ------------------
# (method, on the collection?) -> allowed top-level body keys; PUT {action} values are V2_ACTIONS
V2_WRITES: Mapping[tuple[str, bool], frozenset[str]] = {
    ("POST", True): frozenset({"type", "metadata", "configuration_type", "light_services", "locations"}),
    ("PUT", False): frozenset({"metadata", "light_services", "locations"}),
    ("DELETE", False): frozenset(),
}
V2_ACTIONS: frozenset[str] = frozenset({"start", "stop"})


def check_v2_write(method: str, collection: bool, body: Mapping[str, Any] | None) -> str | None:
    """None when `(method, body)` is one of the four v2 writes, else the refusal reason."""
    m = method.upper()
    if m == "PUT" and not collection and isinstance(body, Mapping) and set(body) == {"action"}:
        return None if body["action"] in V2_ACTIONS else f"action {body['action']!r} not allowed"
    allowed = V2_WRITES.get((m, collection))
    if allowed is None:
        return f"{m} on the {'collection' if collection else 'resource'} is not a v2 write"
    if m == "DELETE":
        return None if not body else "DELETE carries no body"
    if not isinstance(body, Mapping) or not body:
        return "empty body"
    extra = sorted(set(body) - allowed)
    return f"body keys not allowed: {extra}" if extra else None


_LOCALTIME = re.compile(r"^(W[0-9]{1,3}/)?T\d\d:\d\d:\d\d/T\d\d:\d\d:\d\d$")


def _addr(resource: Resource, where: str, text: object) -> Address:
    if not isinstance(text, str):
        raise RefsError(resource, where, f"address is {type(text).__name__}, not str")
    try:
        return parse(text)
    except AddressError as exc:
        raise RefsError(resource, where, str(exc)) from None


def _seq(resource: Resource, where: str, value: object) -> Sequence[Any]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise RefsError(resource, where, "expected a list")
    return value


def _condition(resource: Resource, where: str, cond: object) -> Ref:
    if not isinstance(cond, Mapping):
        raise RefsError(resource, where, "condition is not an object")
    addr = _addr(resource, where + ".address", cond.get("address"))
    if addr.cls is Class.config:
        if addr.subpath != ("localtime",):
            raise RefsError(resource, where, f"unknown config condition {addr.subpath}")
        return Ref(addr, RefKind.trigger, where + ".address")
    fields = _WILD_CONDITIONS.get(addr.cls, {}).get(addr.subpath[:-1])
    if not addr.subpath or fields is None or addr.subpath[-1] not in fields:
        raise RefsError(resource, where, f"unknown condition shape {addr.cls}/N/{'/'.join(addr.subpath)}")
    return Ref(addr, RefKind.trigger, where + ".address")


def _command(resource: Resource, where: str, cmd: object) -> list[Ref]:
    """A rule action or a schedule command: `{address, method, body}`."""
    if not isinstance(cmd, Mapping):
        raise RefsError(resource, where, "command is not an object")
    if cmd.get("method") != "PUT":
        raise RefsError(resource, where, f"unknown method {cmd.get('method')!r}")
    addr = _addr(resource, where + ".address", cmd.get("address"))
    if (addr.cls, addr.subpath) not in _WILD_ACTIONS:
        raise RefsError(resource, where, f"unknown action shape {addr.cls}/N/{'/'.join(addr.subpath)}")
    body = cmd.get("body")
    if not isinstance(body, Mapping):
        raise RefsError(resource, where, "body is not an object")
    out = [Ref(addr, RefKind.target, where + ".address")]
    scene = body.get("scene")
    if scene is not None:
        if addr.cls is not Class.groups:
            raise RefsError(resource, where, "body.scene outside groups/N/action")
        out.append(Ref(_addr(resource, where + ".body.scene", f"/scenes/{scene}"), RefKind.body_scene,
                       where + ".body.scene"))
    return out


def _ids(resource: Resource, where: str, value: object, cls: Class, subpath: tuple[str, ...],
         kind: RefKind) -> list[Ref]:
    out = []
    for i, x in enumerate(_seq(resource, where, value)):
        w = f"{where}[{i}]"
        if not isinstance(x, str):
            raise RefsError(resource, w, "id is not a string")
        try:
            out.append(Ref(Address(cls, x, subpath), kind, w))
        except AddressError as exc:
            raise RefsError(resource, w, str(exc)) from None
    return out


def refs(resource: Resource) -> frozenset[Ref]:
    """Every reference the resource makes. Unknown shapes raise `RefsError`.

    Scene membership refs carry the subpath a recall writes (`lights/N/state`,
    `groups/N/action`) so the target-ownership rule can judge them; group
    membership refs carry none.
    """
    b = resource.body
    out: list[Ref] = []
    match resource.cls:
        case Class.rules:
            for i, c in enumerate(_seq(resource, "conditions", b.get("conditions"))):
                out.append(_condition(resource, f"conditions[{i}]", c))
            for i, a in enumerate(_seq(resource, "actions", b.get("actions"))):
                out.extend(_command(resource, f"actions[{i}]", a))
        case Class.schedules:
            out.extend(_command(resource, "command", b.get("command")))
        case Class.resourcelinks:
            for i, x in enumerate(_seq(resource, "links", b.get("links"))):
                a = _addr(resource, f"links[{i}]", x)
                if a.cls not in _LINKABLE or a.subpath:
                    raise RefsError(resource, f"links[{i}]", f"unknown link shape {x!r}")
                out.append(Ref(a, RefKind.link, f"links[{i}]"))
        case Class.scenes:
            out.extend(_ids(resource, "lights", b.get("lights"), Class.lights, ("state",), RefKind.target))
            group = b.get("group")
            if group is not None:
                out.extend(_ids(resource, "group", [group], Class.groups, ("action",), RefKind.target))
        case Class.groups:
            out.extend(_ids(resource, "lights", b.get("lights"), Class.lights, (), RefKind.target))
            out.extend(_ids(resource, "sensors", b.get("sensors"), Class.sensors, (),
                            RefKind.body_group_sensor))
        case Class.entertainment_configuration:
            for i, ls in enumerate(_seq(resource, "light_services", b.get("light_services"))):
                w = f"light_services[{i}]"
                v1 = ls.get("id_v1") if isinstance(ls, Mapping) else None
                if not isinstance(ls, Mapping) or ls.get("rtype") != "light" or not isinstance(v1, str):
                    raise RefsError(resource, w, "member without a resolved v1 light id")
                a = _addr(resource, w + ".id_v1", v1)
                if a.cls is not Class.lights or a.subpath:
                    raise RefsError(resource, w, f"member {v1!r} is not a light")
                out.append(Ref(Address(Class.lights, a.id, ("state",)), RefKind.target, w))
        case Class.sensors | Class.lights | Class.config:
            pass
    return frozenset(out)


@dataclass(frozen=True, slots=True)
class Violation:
    ref: Ref
    code: str  # OWNERSHIP | MISSING | METHOD | BODY | SHAPE
    reason: str


# --- schedule command locator + EMBED_REFUSED scan ------------------
# A v1 whitelist username: 40 chars of [A-Za-z0-9-] (measured on all four bridges). The client's
# tokeniser-miss sweep uses the same pattern (`hue_bridge_ui.bridge.client` imports it from here).
KEY_SHAPE = re.compile(r"(?<![A-Za-z0-9_-])[A-Za-z0-9-]{40}(?![A-Za-z0-9_-])")
# The ONE field of a schedule create/modify body that may carry a key, and its only shape.
_SCHED_COMMAND = re.compile(
    r"^/api/key:(?P<label>[A-Za-z0-9_-]{1,32})@(?P<hmac8>[0-9a-f]{8})/sensors/(?P<sensor>[0-9]{1,32}|"
    + re.escape(REF_PREFIX) + r"[a-z_][a-z0-9_]{0,26})/state$")


@dataclass(frozen=True, slots=True)
class LocatedCommand:
    """The located `command.address` of a schedule body: its generation token and target sensor."""

    address: str
    label: str
    hmac8: str
    sensor: str


def schedule_command_locator(body: Mapping[str, Any]) -> LocatedCommand | None:
    """`body["command"]["address"]` iff it is `/api/key:<label>@<hmac8>/sensors/<N|$ref>/state` with
    `method == "PUT"`; None otherwise. The ONLY code that finds the key-bearing field of a schedule
    body: the client substitutes the raw key there and nowhere else (no second body parser)."""
    cmd = body.get("command")
    if not isinstance(cmd, Mapping) or cmd.get("method") != "PUT":
        return None
    a = cmd.get("address")
    m = _SCHED_COMMAND.match(a) if isinstance(a, str) else None
    if m is None:
        return None
    return LocatedCommand(str(a), m.group("label"), m.group("hmac8"), m.group("sensor"))


def rekeyed_only(post: Mapping[str, Any], live: Mapping[str, Any]) -> bool:
    """A schedule's live `command` differs from `post` only in the generation of OUR schedule key (a rotation,
    `scripts/rekey_schedules.py`): same method, body and sensor, both labels in `OUR_SCHEDULE_LABELS`. Revert
    pre-flight treats that as self-mutation; anything else in `command` is divergence."""
    a, b = schedule_command_locator(post), schedule_command_locator(live)
    if a is None or b is None or a.label not in OUR_SCHEDULE_LABELS or b.label not in OUR_SCHEDULE_LABELS:
        return False
    ca, cb = post["command"], live["command"]
    return a.sensor == b.sensor and ca.get("body") == cb.get("body") and ca.get("method") == cb.get("method")


def _key_bearing(s: str) -> bool:
    return "/api/" in s or "key:" in s or KEY_SHAPE.search(s) is not None


def _strings(obj: object, where: str) -> list[tuple[str, str]]:
    """Every string in `obj` (dict keys included) with its path. A key-bearing dict key is never copied into the
    path: the diagnostic that refuses a credential must not carry it."""
    if isinstance(obj, str):
        return [(where, obj)]
    if isinstance(obj, Mapping):
        out: list[tuple[str, str]] = []
        for k, v in obj.items():
            name = "<key-bearing key>" if _key_bearing(str(k)) else str(k)
            at = f"{where}.{name}" if where else name
            out += [(at, str(k))] + _strings(v, at)
        return out
    if isinstance(obj, (list, tuple)):
        return [x for i, v in enumerate(obj) for x in _strings(v, f"{where}[{i}]")]
    return []


def embed_violations(body: Mapping[str, Any], held: frozenset[str],
                     labels: frozenset[str] = OUR_SCHEDULE_LABELS) -> list[str]:
    """EMBED_REFUSED, field-scoped to a schedule create/modify body. Returns every reason
    the body must not leave: a `command` that is not the located shape, a located token whose label is
    not ours or whose generation (hmac8) the client holds no raw key for, and any `/api/`, `key:` or
    key-shaped text anywhere else in the body. `[]` = clean."""
    out: list[str] = []
    loc = schedule_command_locator(body)
    if "command" in body:
        if loc is None:
            out.append("command: not /api/key:<label>@<hmac8>/sensors/N/state with method PUT")
        elif loc.label not in labels:
            out.append(f"command.address: label {loc.label!r} is not a schedule key of ours")
        elif loc.hmac8 not in held:
            out.append(f"command.address: generation @{loc.hmac8} is not a key this client holds")
    for where, s in _strings(body, ""):
        if loc is not None and where == "command.address" and s == loc.address:
            continue
        if _key_bearing(s):
            out.append(f"{where}: key-bearing text outside command.address")
    return out


# The compiled schedule create body, keys -> required. `autodelete` is absent on the unbounded
# forms (F1 W-mask, F3 `R/`): the bridge refuses `autodelete:false` there (error 6, measured
# for both). F2 / F4 keep `autodelete:false`.
UNBOUNDED_FORMS: frozenset[str] = frozenset({"F1", "F3"})
SCHEDULE_CREATE_KEYS: frozenset[str] = frozenset(
    {"name", "description", "command", "localtime", "status", "autodelete", "recycle"})


def check_compiled_schedule(resource: Resource) -> list[Violation]:
    """Compiled-shape allowlist for a schedule of ours: the located command (PUT
    `{status|flag}` on a sensor, our schedule label), `localtime` in `LOCALTIME_FORMS`,
    `recycle:false`, `autodelete:false` on F2/F4 and absent on F1/F3 (`UNBOUNDED_FORMS`)."""
    b = resource.body
    here = Ref(resource.address, RefKind.target, "")
    out: list[Violation] = []
    extra = sorted(set(b) - SCHEDULE_CREATE_KEYS)
    if extra:
        out.append(Violation(here, "BODY", f"schedule keys not allowed: {extra}"))
    loc = schedule_command_locator(b)
    if loc is None:
        out.append(Violation(here, "SHAPE", "command must be PUT /api/key:<label>@<hmac8>/sensors/N/state"))
    else:
        if loc.label not in OUR_SCHEDULE_LABELS:
            out.append(Violation(here, "OWNERSHIP", f"command key label {loc.label!r} is not ours"))
        cmd = b["command"]
        body = cmd.get("body")
        if not isinstance(body, Mapping) or not body or set(body) - {"status", "flag"}:
            out.append(Violation(here, "BODY", "command body must be {status} or {flag}"))
    form = localtime_form(b.get("localtime"))
    if form is None:
        out.append(Violation(here, "SHAPE", f"localtime {b.get('localtime')!r} is not one of LOCALTIME_FORMS"))
    if b.get("recycle") is not False:
        out.append(Violation(here, "SHAPE", "recycle must be false"))
    if b.get("status") not in ("enabled", "disabled"):
        out.append(Violation(here, "SHAPE", "status must be enabled/disabled"))
    if form is not None:
        if form.form in UNBOUNDED_FORMS:
            if "autodelete" in b:
                out.append(Violation(here, "SHAPE", f"an {form.form} schedule carries no autodelete (bridge error 6)"))
        elif b.get("autodelete") is not False:
            out.append(Violation(here, "SHAPE", "autodelete must be false"))
    return out


_CHECKED_KINDS = frozenset({RefKind.target, RefKind.body_scene, RefKind.link})
_SHARED_STATE = frozenset({(Class.lights, ("state",)), (Class.groups, ("action",))})


def check_targets(resource: Resource, ctx: OwnershipContext) -> list[Violation]:
    """Target-ownership rule: target/body_scene/link refs must resolve to `ours`
    (or `ours_pending` for an intra-plan `$ref`), or to `shared_unowned` through a
    state-only subpath. `trigger` refs may point anywhere."""
    out: list[Violation] = []
    for ref in sorted(refs(resource), key=lambda r: r.where):
        if ref.kind not in _CHECKED_KINDS:
            continue
        if ref.addr.is_ref:
            continue  # resolves to ours_pending inside the plan
        live = ctx.view.get(ref.addr.resource)
        if live is None:
            out.append(Violation(ref, "MISSING", "target not present on the bridge"))
            continue
        own = classify(live, ctx).ownership
        if own in (Ownership.ours, Ownership.ours_pending):
            continue
        if own is Ownership.adopted and ref.kind is RefKind.body_scene:
            continue  # a recall may name an adopted scene (never store into it)
        if own is Ownership.shared_unowned and ref.kind is RefKind.target and \
                (ref.addr.cls, ref.addr.subpath) in _SHARED_STATE:
            continue
        out.append(Violation(ref, "OWNERSHIP", f"{ref.kind} resolves to {own}"))
    return out


def reverse_refs(addr: Address, bridge: Sequence[Resource]) -> list[tuple[Resource, Ref]]:
    """Every (referrer, ref) on the bridge whose ref points at `addr`'s resource."""
    target = addr.resource
    hits: list[tuple[Resource, Ref]] = []
    for res in bridge:
        for ref in refs(res):
            if ref.addr.resource == target:
                hits.append((res, ref))
    return hits


def check_compiled(resource: Resource) -> list[Violation]:
    """Method/body/shape allowlist for a *compiled* resource (rules only in v0.1)."""
    out: list[Violation] = []
    if resource.cls is not Class.rules:
        dummy = Ref(resource.address, RefKind.target, "")
        return [Violation(dummy, "SHAPE", f"{resource.cls} is not authored in v0.1")]
    for ref in sorted(refs(resource), key=lambda r: r.where):
        if ref.kind is RefKind.trigger:
            fields = COMPILED_CONDITIONS.get(ref.addr.cls, {})
            sub, last = ref.addr.subpath[:-1], ref.addr.subpath[-1:]
            if not last or last[0] not in fields.get(sub, frozenset()):
                out.append(Violation(ref, "SHAPE", "condition shape not compiled in v0.1"))
        elif ref.kind is RefKind.target and (ref.addr.cls, ref.addr.subpath) not in COMPILED_ACTIONS:
            out.append(Violation(ref, "SHAPE", "action target not compiled in v0.1"))
    for i, cond in enumerate(resource.body.get("conditions") or []):
        if isinstance(cond, Mapping) and str(cond.get("address", "")).endswith("/config/localtime"):
            if not isinstance(cond.get("value"), str) or not _LOCALTIME.match(cond["value"]):
                out.append(Violation(Ref(parse("/config/localtime"), RefKind.trigger, f"conditions[{i}]"),
                                     "SHAPE", "localtime window must be [W<mask>/]Thh:mm:ss/Thh:mm:ss"))
    for i, act in enumerate(resource.body.get("actions") or []):
        where = f"actions[{i}]"
        a = parse(act["address"])
        ref = Ref(a, RefKind.target, where + ".address")
        if act.get("method") not in COMPILED_METHODS:
            out.append(Violation(ref, "METHOD", f"method {act.get('method')!r} not allowed"))
        allowed = COMPILED_ACTIONS.get((a.cls, a.subpath))
        if allowed is None:
            continue  # already reported as SHAPE
        extra = sorted(set(act.get("body", {})) - allowed)
        if extra:
            out.append(Violation(ref, "BODY", f"body keys not allowed: {extra}"))
    return out
