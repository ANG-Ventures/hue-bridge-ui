"""`BridgeWriter`: the single mutating chokepoint.

`execute(plan)`:
  1. allowlist (`writable_bridges`, fail closed) + principal recorded
  2. re-read the bridge; for every op run `ownership()` × `WriteKind` and the
     target-ownership rule over `refs()`, the body allowlist, and for a
     delete the typed confirmation + reverse-reference check
  3. `/capabilities` with the reserve floor
  4. per op: journal `intent` (pre-image) -> write -> readback -> journal `outcome`
     (`ok | lost_race`), resolving `$ref:<sym>` from each create's response
  5. journal `write_log` carrying the whole receipt; the `state.db` projection is
     advanced record by record from the journal

`revert(receipt_id)` pre-flights every resource the receipt touched against its
post-image under `VOLATILE_V1[revert_preflight]` + `self_mutated`; any divergence ->
refuse all, write nothing. Otherwise it executes the inverse as its own plan.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import secrets
import sys
import threading
import time
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, assert_never

from hue_bridge_ui.bridge.client import DEFAULT_CA, BridgeError, ReadOnlyBridgeClient, hmac8
from hue_bridge_ui.capacity import RESERVE
from hue_bridge_ui.config import owner, principals
from hue_bridge_ui.core import cleanup
from hue_bridge_ui.core.address import REF_PREFIX, Address, AddressError, Class, Resource, canonical, parse
from hue_bridge_ui.core.adopt import adopt_fingerprint, adoption_legs
from hue_bridge_ui.core.bridges import bridge_ids
from hue_bridge_ui.core.cleanup import Row
from hue_bridge_ui.core.ownership import (OWNER_BEARING, MappingView, Ownership, OwnershipContext, WriteKind, classify,
                                   permitted, write_kind)
from hue_bridge_ui.core.receipts import AdoptLeg, OpKind, OpOutcome, Receipt, ReceiptOp, RecordKind, landed_create
from hue_bridge_ui.core.bundle import bundle_problems
from hue_bridge_ui.core.refs import (
    COMPILED_ACTIONS, SCHEDULE_CREATE_KEYS, RefKind, RefsError, check_compiled, check_compiled_schedule, check_targets,
    embed_violations, refs, rekeyed_only, reverse_refs,
)
from hue_bridge_ui.core.tag import place_tag, recorded_tag, tag_for, tag_of
from hue_bridge_ui.core.volatility import Role, ignored, light_fields, self_mutated, volatile_fields
from hue_bridge_ui.writer.allowlist import Allowlist
from hue_bridge_ui.writer.diff import changed_paths
from hue_bridge_ui.writer.errors import Code, WriteFailed, WriteRefused, WriteUnverified
from hue_bridge_ui.writer.journal import Journal, ReceiptStore, adopt_from_json, pending_plans, receipt_to_json
from hue_bridge_ui.writer.session import BridgeRejected, EmbedRefused, MutatingSession

__all__ = ["BridgeWriter", "Gate", "IMPORT_STATES", "Op", "Plan", "STRICT",
           "bridge_read", "device_config_violation", "import_bridges", "is_device_config", "light_signature",
           "reserve_exceptions", "restore_state", "signature_matches", "subst_refs"]

AlertHook = Callable[[str, str, str], None]
log = logging.getLogger("hue_bridge_ui.writer")
# called before op `i` with every `$ref` symbol resolved so far (`$ref:m` -> (id, recorded tag));
# raising aborts the plan there, closing it failed (the caller's cleanup runs on its receipt)
Gate = Callable[[int, Mapping[str, tuple[str, str]]], None]
# called with (op index, created id) after a create's outcome is journaled and before the plan closes; raising
# closes the plan FAILED (`cleanup_pending` when the plan asks for it) in that same record
AfterCreate = Callable[[int, str], None]
STRICT: frozenset[OpOutcome] = frozenset()  # `execute(allow=)` default: only `ok` passes
# the one package that may call `BridgeWriter.foreign_delete`, and its batch cap
_DOOR = "hue_bridge_ui.cleanup"
FOREIGN_DELETE_CAP = 30

# What a plan may CREATE: rules, CLIP memory sensors, scenes (v0.1), the install's one resourcelink bundle
# (v0.2; its shape is `core.bundle`'s, checked on every create) and, v0.2, schedules in the compiled
# clock shape only (`check_compiled_schedule` + EMBED_REFUSED).
_CREATABLE = frozenset({Class.rules, Class.sensors, Class.scenes, Class.schedules, Class.resourcelinks})
_CLIP_MEMORY = ("CLIPGenericStatus", "CLIPGenericFlag")
_MEMORY_FIELD: Mapping[str, str] = {"CLIPGenericStatus": "status", "CLIPGenericFlag": "flag"}
# Body keys a structural PUT on an `ours` resource may carry, per (class, subpath).
_STRUCTURAL_KEYS: Mapping[tuple[Class, tuple[str, ...]], frozenset[str]] = {
    (Class.scenes, ()): frozenset({"name", "lights", "lightstates"}),
    (Class.rules, ()): frozenset({"name", "status", "conditions", "actions"}),
    (Class.sensors, ()): frozenset({"name"}),
    (Class.sensors, ("config",)): frozenset({"on"}),
    (Class.sensors, ("state",)): frozenset({"status", "flag"}),
    # a rekey rewrites `command` (`scripts/rekey_schedules.py`); `status` arms/disarms
    (Class.schedules, ()): frozenset({"name", "status", "command"}),
}
_CREATE_KEYS: Mapping[Class, frozenset[str]] = {
    Class.schedules: SCHEDULE_CREATE_KEYS,
    Class.scenes: frozenset({"name", "lights", "type", "recycle", "lightstates"}),
    Class.rules: frozenset({"name", "conditions", "actions", "status", "recycle"}),
    Class.sensors: frozenset({"name", "type", "modelid", "swversion", "uniqueid", "manufacturername", "recycle",
                              "state", "config"}),
    Class.resourcelinks: frozenset({"name", "description", "type", "classid", "recycle", "links"}),
}
_LIGHT_STATE_KEYS = COMPILED_ACTIONS[(Class.lights, ("state",))]
# the ONLY addresses and body keys a `device_config` op may carry, on a
# `shared_unowned` physical device. Address -> keys; a sensor's `config` row depends on its type.
# `startup` is the one nested key: sub-keys `mode`, `configured`, `customsettings` {bri, ct, xy}.
_DEVICE_CONFIG_LIGHT: Mapping[tuple[str, ...], frozenset[str]] = {
    (): frozenset({"name"}),
    ("config",): frozenset({"startup"}),
}
_DEVICE_CONFIG_SENSOR_CONFIG: Mapping[str, frozenset[str]] = {
    "ZLLPresence": frozenset({"sensitivity", "ledindication", "on"}),
    "ZLLLightLevel": frozenset({"tholddark", "tholdoffset"}),
    "ZLLSwitch": frozenset({"devicemode"}),
}
_STARTUP_KEYS = frozenset({"mode", "configured", "customsettings"})
_STARTUP_CUSTOM_KEYS = frozenset({"bri", "ct", "xy"})
# relative light writes (`*_inc`): not accepted by `execute` (see `_validate`)
_RELATIVE = frozenset({"bri_inc", "ct_inc", "hue_inc", "sat_inc", "xy_inc"})
_GROUP_ACTION_KEYS = COMPILED_ACTIONS[(Class.groups, ("action",))]
_REF_TEXT = re.compile(re.escape(REF_PREFIX) + r"[a-z_][a-z0-9_]{0,26}")
_DISABLE_ONLY: Mapping[str, Any] = {"status": "disabled"}
_REQUIRED: Any = object()  # `Op.expect_tag` sentinel: absent (refused on a modify/delete)
# an import record's states, in order (`restored` and `kept` end a trial; `retired` follows `kept`)
IMPORT_STATES = ("diffed", "trial", "restored", "kept", "retired")
_ADOPT_STATUS = frozenset({"enabled", "disabled"})


def reserve_exceptions(env: Mapping[str, str] | None = None) -> Mapping[str, tuple[str, int]]:
    """ (a): `HUE_BRIDGE_UI_RESERVE_EXCEPTION` "BRIDGEID:rules:N[,...]", re-read on every call: on that bridge the
    rule reserve drops to N for exactly ONE import plan (its import id). Unset/empty = none; a malformed entry
    raises `ValueError`."""
    import os
    out: dict[str, tuple[str, int]] = {}
    for item in ((os.environ if env is None else env).get("HUE_BRIDGE_UI_RESERVE_EXCEPTION") or "").split(","):
        if not item.strip():
            continue
        bid, _, rest = item.strip().partition(":")
        cls, _, n = rest.partition(":")
        if cls != "rules" or not n.isdigit() or int(n) > RESERVE[cls]:
            raise ValueError(f"HUE_BRIDGE_UI_RESERVE_EXCEPTION: {item.strip()!r} is not BRIDGEID:rules:N "
                             f"(N <= {RESERVE['rules']})")
        out.update({b: (cls, int(n)) for b in bridge_ids(bid, "HUE_BRIDGE_UI_RESERVE_EXCEPTION")})
    return out


def import_bridges(env: Mapping[str, str] | None = None) -> frozenset[str]:
    """`HUE_BRIDGE_UI_IMPORT_BRIDGES`, re-read on every call: exact 16-hex ids, empty/unset = refuse all, a
    malformed id raises (fail startup / fail the execute)."""
    import os
    return bridge_ids((os.environ if env is None else env).get("HUE_BRIDGE_UI_IMPORT_BRIDGES"),
                      "HUE_BRIDGE_UI_IMPORT_BRIDGES")


@dataclass(frozen=True, slots=True)
class Op:
    """One mutation. `create`: `addr = Address(cls, "$ref:<sym>")`, body without tag/owner.
    `modify`: `addr` carries the subpath written (`lights/8/state`, `scenes/<id>`).
    `delete`: `addr` is the resource."""

    kind: OpKind
    addr: Address
    body: Mapping[str, Any] | None = None
    # identity: the tag the live target must carry. A modify/delete of a
    # resource whose live tag differs (the bridge reused the id) is refused, never written.
    # REQUIRED on every op that addresses an existing resource: a modify/delete
    # constructed without it raises. `None` is a value, not an absence: "the target carries no tag"
    # (a light, a group, a foreign or untagged resource), and the writer checks it like any other.
    # On a `$ref` target (created earlier in the same plan) the create's own tag is the identity.
    expect_tag: str | None = _REQUIRED
    # device_config only: the physical device's `uniqueid` the target must still carry. A light or
    # a ZLL sensor has no tag, so `expect_tag=None` cannot tell a device re-paired at the same id from the one the
    # op was built for. None = pin to what `_validate` reads.
    expect_uniqueid: str | None = None
    # Device inverse: compare the receipted post-image again on the last pre-write read.
    expect_device_config: Mapping[str, Any] | None = None
    # an `adopt` op only: the import record it is bound to
    import_id: str | None = None
    # Import preview's original status, checked again immediately before adoption (fingerprints omit status).
    expect_status: str | None = None

    def __post_init__(self) -> None:
        if self.kind in (OpKind.adopt, OpKind.release):
            if self.import_id is None and self.kind is OpKind.adopt:
                raise TypeError(f"adopt {canonical(self.addr)}: import_id is required")
            if self.expect_tag is _REQUIRED:
                object.__setattr__(self, "expect_tag", None)  # adopted resources are foreign: no tag of ours
            return
        if self.kind is OpKind.create:
            if self.expect_tag is not _REQUIRED and self.expect_tag is not None:
                raise ValueError(f"create {canonical(self.addr)}: expect_tag is for existing resources")
            object.__setattr__(self, "expect_tag", None)
            return
        if self.expect_tag is _REQUIRED:
            raise TypeError(f"{self.kind.value} {canonical(self.addr)}: expect_tag is required")


@dataclass(frozen=True, slots=True)
class Plan:
    bridge_id: str
    automation_id: str
    ops: tuple[Op, ...]
    source_snapshot: Mapping[str, Any] = field(default_factory=dict)
    # a failed plan's closing receipt carries `cleanup_pending: true` in the SAME journal record
    # no crash window between "closed" and "marked for cleanup"
    cleanup_on_failure: bool = False


def restore_state(pre_state: Mapping[str, Any], fields: frozenset[str] | None = None) -> dict[str, Any]:
    """The ONE light `state` body that puts a light back exactly, on or off.

    Measured on the dev bridge (2026-10-26, light 8): a single PUT `{bri, ct, xy, on: false}`
    on an off light is accepted and restores bri, ct, xy and colormode; the bridge picks the
    colormode by priority xy > ct > hs. So the body carries bri, the active colour, and in
    `xy` mode also `ct` (kept, not derived). `on` is always in the same body, so an off light
    takes bri/colour without error 201.
    """
    body: dict[str, Any] = {}
    if "bri" in pre_state:
        body["bri"] = pre_state["bri"]
    mode = pre_state.get("colormode")
    if mode == "xy" and "xy" in pre_state:
        if "ct" in pre_state:
            body["ct"] = pre_state["ct"]
        body["xy"] = pre_state["xy"]
    elif mode == "ct" and "ct" in pre_state:
        body["ct"] = pre_state["ct"]
    elif mode == "hs" and "hue" in pre_state:
        body["hue"], body["sat"] = pre_state["hue"], pre_state.get("sat")
    body["on"] = bool(pre_state.get("on"))
    body["transitiontime"] = 0
    if fields is None:
        return body
    # only what the op wrote; colour is one unit (`light_fields`). `on` is
    # ALWAYS carried from the pre-image: a bri/colour body without `on` on a
    # light that is off would turn it on (or be refused). Revert pre-flight compares `on` on every
    # light it restores, so this never overwrites someone else's on/off.
    keep = {"transitiontime", "on"} | ({"bri"} if "state.bri" in fields else set())
    if "state.colormode" in fields:
        keep |= {"ct", "xy", "hue", "sat"}
    return {k: v for k, v in body.items() if k in keep}


def light_signature(state: Mapping[str, Any]) -> dict[str, Any]:
    """Exactly the fields `restore_state` puts back, as the bridge reports them, on or off.
    (In `ct`/`hs` mode the bridge derives xy from the active colour; those are not compared.)"""
    out: dict[str, Any] = {"on": bool(state.get("on")), "bri": state.get("bri"), "colormode": state.get("colormode")}
    mode = state.get("colormode")
    if mode == "xy":
        out["xy"], out["ct"] = state.get("xy"), state.get("ct")
    elif mode == "ct":
        out["ct"] = state.get("ct")
    elif mode == "hs":
        out["hue"], out["sat"] = state.get("hue"), state.get("sat")
    return {k: v for k, v in out.items() if v is not None}


def drift_signature(state: Mapping[str, Any]) -> dict[str, Any]:
    """What revert pre-flight compares on a light: on, bri, colormode and the ACTIVE colour only.
    A light in xy mode keeps a ct the bridge derives from xy, and that ct moves on its own after a
    recall (measured on a test bridge's light 8, 2026-10-27: 366 -> 443 with xy unchanged). Comparing it would
    refuse every revert after a scene recall. A real change to the light's colour moves the active
    colour, so this still catches it."""
    sig = light_signature(state)
    if sig.get("colormode") == "xy":
        sig.pop("ct", None)
    return sig


def signature_matches(pre: Mapping[str, Any], readback: Mapping[str, Any],
                      gamut: Sequence[Sequence[float]] | None = None) -> bool:
    """THE restored-light comparator: `readback` (a light's v1 `state`) shows the
    pre-image `pre` on every field `restore_state` puts back, at the bridge's own tolerances (xy
    quantisation and gamut clamp): the same `drift_signature` + `_same_light_attr` comparison v0.1
    revert pre-flight runs per light. Off is not a wildcard (bri/colour of an off light are compared)."""
    a, b = drift_signature(pre), drift_signature(readback)
    return set(a) == set(b) and all(_same_light_attr(k, a[k], b[k], gamut) for k in a)


_RETRY_429 = (0.5, 1.0, 2.0, 4.0)
# Bridge error 10 "change already in progress for parameter X": a ZLL device serializes config changes and the
# bridge refuses a second PUT inside the settle window (measured on a sensor's
# ledindication). Nothing of a refused-by-10 envelope landed, so a device_config PUT is resent,
# bounded 6 x 10 s.
_RETRY_BUSY = (10.0,) * 6


def _busy_only(e: BridgeError) -> bool:
    """Every entry of the rejection envelope is a type-10 error: the bridge applied none of it."""
    body = e.body if isinstance(e, BridgeRejected) else None
    return (isinstance(body, list) and bool(body)
            and all(isinstance(x, dict) and set(x) == {"error"} and isinstance(x["error"], dict)
                    and x["error"].get("type") == 10 for x in body))


def bridge_read(fn: Callable[[], Any], *, sleep: Callable[[float], None] = time.sleep) -> Any:
    """Run one read, backing off on HTTP 429 (the bridge rate-limits read bursts; measured on the
    dev bridge 2026-10-26). Any other error propagates: a failed read is never "no resource"."""
    for delay in (*_RETRY_429, None):
        try:
            return fn()
        except BridgeError as e:
            if "HTTP 429" not in str(e) or delay is None:
                raise
            sleep(delay)
    raise AssertionError("unreachable")


def referrer_identity(res: Resource) -> str:
    """WHICH rule a foreign referrer is, not where it lives: a hash of the fields
    that make it that rule (name, owner, creation stamp, conditions, actions) and its tag. The tag alone is
    not enough: a rule rewritten under the same id keeps a tagged name. `status`,
    `lasttriggered` and the counters move on their own and are left out. A rule replaced under the same id, or
    edited, hashes differently."""
    keep = {k: res.body.get(k) for k in ("name", "owner", "created", "conditions", "actions")}
    keep["tag"] = tag_of(res)
    return "sha256:" + hashlib.sha256(json.dumps(keep, sort_keys=True, default=str).encode()).hexdigest()


def poison_waived(recorded: Mapping[str, str], referrer: Resource) -> bool:
    """The ID_POISONED identity waiver, ONE predicate for the writer and the recording proxy: a foreign
    `referrer` may keep naming a resource we delete only when `recorded` (referrer -> `referrer_identity`, captured
    for the id before our create took it) lists it AND it is still that same rule."""
    return recorded.get(canonical(referrer.address)) == referrer_identity(referrer)


def _now() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _device_config_keys(cls: Class, subpath: tuple[str, ...], target: Mapping[str, Any]) -> frozenset[str] | None:
    """The keys for a device_config write to (`cls`, `subpath`) of `target` (its live body), or None when
    the address is not a row at all. A sensor's row is chosen by its `type` (name: any ZLL sensor); a
    sensor type with no row (ZLLTemperature, a dimmer's config, a ZGP tap) has the address but an EMPTY key
    set: every key is off-table."""
    if cls is Class.lights:
        return _DEVICE_CONFIG_LIGHT.get(subpath)
    stype = str(target.get("type") or "")
    if cls is Class.sensors and subpath == ():
        return frozenset({"name"}) if stype.startswith("ZLL") else frozenset()
    if cls is Class.sensors and subpath == ("config",):
        return _DEVICE_CONFIG_SENSOR_CONFIG.get(stype, frozenset())
    return None


def _uniqueid(body: Mapping[str, Any]) -> str | None:
    u = body.get("uniqueid")
    return u if isinstance(u, str) else None


def is_device_config(own: Ownership, method: str, addr: Address, target: Mapping[str, Any]) -> bool:
    """the ONE classifier for the writer and the recording proxy: a PUT whose target classifies
    `shared_unowned` and whose address is a row. The keys are checked separately
    (`device_config_violation`), so an off-table key on a address is refused SHAPE, never re-read
    as some other kind. `ours` CLIP-sensor `config`/`name` writes are not `shared_unowned`: never this."""
    return (own is Ownership.shared_unowned and method.upper() == "PUT"
            and _device_config_keys(addr.cls, addr.subpath, target) is not None)


def device_config_violation(addr: Address, body: Mapping[str, Any], target: Mapping[str, Any]) -> str | None:
    """Why `body` is not a body for `addr`, or None. `startup` carries only `mode`,
    `configured` and `customsettings`, and `customsettings` only `bri`, `ct`, `xy`."""
    keys = _device_config_keys(addr.cls, addr.subpath, target)
    if keys is None:
        return f"{canonical(addr)}: not a device_config address"
    if not body:
        return f"{canonical(addr)}: empty body"
    extra = sorted(set(body) - keys)
    if extra:
        return f"{canonical(addr)}: {extra}"
    if addr.cls is Class.sensors and "name" in body and tag_of(Resource(Class.sensors, addr.id, {"name": body["name"]})):
        return f"{canonical(addr)}: name ends with an ownership tag"
    if addr.cls is Class.sensors and "name" in body \
            and tag_of(Resource(Class.sensors, addr.id, {"name": target.get("name")})):
        # its inverse would write that suffix back, which the line above refuses: never undoable
        return f"{canonical(addr)}: current name ends with an ownership tag; a rename could not be undone"
    st = body.get("startup")
    if "startup" in body:
        if not isinstance(st, Mapping) or not st:
            return f"{canonical(addr)}: startup must be a non-empty object"
        bad = sorted(set(st) - _STARTUP_KEYS)
        if bad:
            return f"{canonical(addr)}: startup.{bad}"
        cs = st.get("customsettings")
        if "customsettings" in st and (not isinstance(cs, Mapping) or set(cs) - _STARTUP_CUSTOM_KEYS):
            return f"{canonical(addr)}: startup.customsettings keys must be within bri, ct, xy"
        if isinstance(cs, Mapping):
            if not isinstance(_node(target, ("config", "startup")).get("customsettings"), Mapping):
                # an object the device does not have: the inverse could not remove it
                return f"{canonical(addr)}: startup.customsettings absent on the device"
            old = _node(target, ("config", "startup", "customsettings"))
            extra, missing = sorted(set(cs) - set(old)), sorted(set(old) - set(cs))
            if extra or missing:
                return f"{canonical(addr)}: startup.customsettings extra={extra} missing={missing}"
    return None


def subst_refs(obj: Any, refs_: Mapping[str, str]) -> Any:
    """Replace every `$ref:<sym>` occurrence (ids, address text) with the created id."""
    if not refs_:
        return obj
    blob = json.dumps(obj)

    def sub(m: re.Match[str]) -> str:
        if m.group(0) not in refs_:
            raise WriteRefused(Code.SHAPE, "unresolved_ref", m.group(0))
        return refs_[m.group(0)]
    return json.loads(_REF_TEXT.sub(sub, blob))


_subst = subst_refs


def _resolved_id(addr: Address, created: Mapping[str, tuple[Class, str]]) -> str:
    """The real id behind a `$ref:<sym>` (or the id itself). A symbol resolves only in the class
    that created it: `rules/$ref:m` never reaches the rule that happens to
    share a created sensor's numeric id."""
    if not addr.is_ref:
        return addr.id
    if addr.id not in created:
        raise WriteRefused(Code.OWNERSHIP, "ref_undefined", addr.id)
    cls, id_ = created[addr.id]
    if cls is not addr.cls:
        raise WriteRefused(Code.OWNERSHIP, "ref_class_mismatch", f"{canonical(addr)}: {addr.id} is a {cls.value}")
    return id_


def _check_plan_refs(i: int, op: Op, pending: Mapping[str, Resource]) -> None:
    """Every `$ref` an op uses (its own address unless it is the create, and every embedded ref
    in its body) names a symbol a PRECEDING create defined, in the class that create made.
    Anything else could resolve to a foreign resource sharing the id."""
    uses: list[tuple[Address, str]] = []
    if op.kind is not OpKind.create and op.addr.is_ref:
        uses.append((op.addr, "addr"))
    if op.body is not None:
        try:
            uses += [(r.addr, r.where) for r in refs(Resource(op.addr.cls, op.addr.id, dict(op.body)))
                     if r.addr.is_ref]
        except RefsError as e:
            raise WriteRefused(Code.REFS, "refs_unparseable", str(e)) from None
        text = json.dumps(op.body)
        known = {a.id for a, _ in uses}
        for m in _REF_TEXT.finditer(text):  # a $ref in text refs() does not parse as an address
            if m.group(0) not in known and m.group(0) not in pending:
                raise WriteRefused(Code.OWNERSHIP, "ref_undefined", f"op {i}: {m.group(0)}")
    for addr, where in uses:
        res = pending.get(addr.id)
        if res is None:
            raise WriteRefused(Code.OWNERSHIP, "ref_undefined", f"op {i} {where}: {addr.id}")
        if res.cls is not addr.cls:
            raise WriteRefused(Code.OWNERSHIP, "ref_class_mismatch",
                               f"op {i} {where}: {canonical(addr)} but {addr.id} is a {res.cls.value}")


class _PartiallyApplied(Exception):
    """A failed op (rejected, or its response lost) whose effect is on the bridge; carries its
    receipt op (`ok` when the live bridge shows the write, `unknown` when it cannot say)."""

    def __init__(self, op: ReceiptOp, cause: BridgeError) -> None:
        super().__init__(str(cause))
        self.op = op
        self.cause = cause


def written_mask(addr: Address, body: Mapping[str, Any] | None,
                 recalled: Mapping[str, Any] | None = None,
                 members: Iterable[str] | None = None) -> frozenset[str] | None:
    """What a modify writes, as dotted fields of the resource. `None` = the whole resource
    (a create/delete, or a scene recall whose scene could not be read).

    A scene recall writes only the scene's lights that are in the group, and on each only the
    attributes its lightstate carries: those are
    `_members.<light>.state.<field>` entries, `state.on` always (restore carries `on`)."""
    if body is None:
        return None
    if addr.cls is Class.lights and addr.subpath == ("state",):
        return light_fields(body)
    if addr.cls is Class.groups and addr.subpath == ("action",):
        if "scene" not in body:
            return light_fields(body)
        if recalled is None:
            return None
        group = None if members is None else {str(m) for m in members}
        hit: set[str] = set()
        for lid, want in recalled.items():
            if group is not None and str(lid) not in group:
                continue  # a scene light that is not in this group: the recall does not set it
            fields = light_fields(want if isinstance(want, Mapping) else {}) | {"state.on"}
            hit |= {f"_members.{lid}.{f}" for f in fields}
        # a recall that reaches none of the group's lights per the scene read is not trusted to
        # have written nothing: whole resource
        return frozenset(hit) if hit else None
    prefix = "".join(f"{s}." for s in addr.subpath)
    out: set[str] = set()
    for k, v in body.items():
        if k == "transitiontime":
            continue
        if k == "lightstates" and isinstance(v, Mapping):
            out |= {f"{prefix}lightstates.{lid}" for lid in v}  # a PUT replaces each light's entry (measured)
        elif k == "startup" and addr.cls is Class.lights and isinstance(v, Mapping):
            # device_config: only the startup sub-keys written; `customsettings` per member
            for s_, x in v.items():
                if s_ == "customsettings" and isinstance(x, Mapping) and x:
                    out |= {f"{prefix}startup.customsettings.{m}" for m in x}
                else:
                    out.add(f"{prefix}startup.{s_}")
        else:
            out.add(prefix + k)
    return frozenset(out)


def _intent_mask(rec: Mapping[str, Any]) -> frozenset[str] | None:
    w = rec.get("written")
    return frozenset(str(x) for x in w) if isinstance(w, list) else None


def member_mask(written: frozenset[str] | None, lid: str) -> frozenset[str] | None:
    """The `state.*` fields a group-action op wrote on member light `lid`. `None` = all of it;
    empty = the op did not touch this light (a recall of a scene that does not cover it)."""
    if written is None:
        return None
    if any(w.startswith("_members.") for w in written):
        p = f"_members.{lid}."
        return frozenset(w[len(p):] for w in written if w.startswith(p))
    return written


def _union(a: frozenset[str] | None, b: frozenset[str] | None) -> frozenset[str] | None:
    return None if a is None or b is None else a | b


def accepted_body(addr: Address, body: Mapping[str, Any], envelope: Any) -> dict[str, Any]:
    """The part of a PUT body the bridge's mixed envelope reports as `success`. A rejected key,
    or one the envelope does not name, was not accepted."""
    base = canonical(addr).rstrip("/") + "/"
    # Middle echoes a PUT to `/lights/N/config` at `/lights/N/config/config/...` (measured):
    # `config/` repeated once under a `config` address is the same field
    dup = base + "config/" if addr.subpath == ("config",) else None
    keys: set[str] = set()
    lids: set[str] = set()
    subs: set[str] = set()  # a light's `startup` sub-keys the envelope answered `success`
    members: set[str] = set()  # `startup.customsettings` members answered `success`
    whole_cs = False  # `customsettings` answered as one object
    for item in envelope if isinstance(envelope, list) else []:
        ok = item.get("success") if isinstance(item, Mapping) else None
        if not isinstance(ok, Mapping):
            continue
        for p in ok:
            if not str(p).startswith(base):
                continue
            seg = str(p)[len(dup if dup and str(p).startswith(dup) else base):].split("/")
            if seg and seg[0]:
                keys.add(seg[0])
                if seg[0] == "lightstates" and len(seg) > 1:
                    lids.add(seg[1])
                if seg[0] == "startup":
                    # `customsettings` answered at a parent path names the members it carries
                    val = ok[p]
                    if len(seg) > 2 and seg[1] == "customsettings":
                        subs.add(seg[1])
                        members.add(seg[2])
                    elif len(seg) > 1:
                        subs.add(seg[1])
                        if seg[1] == "customsettings":
                            if isinstance(val, Mapping):
                                members.update(str(m) for m in val)
                            else:
                                whole_cs = True
                    elif isinstance(val, Mapping):
                        subs.update(val)
                        cs_ack = val.get("customsettings")
                        if isinstance(cs_ack, Mapping):
                            members.update(str(m) for m in cs_ack)
                        elif "customsettings" in val:
                            whole_cs = True
    out: dict[str, Any] = {}
    for k, v in body.items():
        if k not in keys or k == "transitiontime":
            continue
        if k == "lightstates" and isinstance(v, Mapping):
            v = {lid: st for lid, st in v.items() if lid in lids}
            if not v:
                continue
        if k == "startup" and addr.cls is Class.lights and isinstance(v, Mapping):
            v = {sk: sv for sk, sv in v.items() if sk in subs}
            cs = v.get("customsettings")
            if isinstance(cs, Mapping) and not whole_cs:
                v["customsettings"] = {m: x for m, x in cs.items() if m in members}
                if not v["customsettings"]:
                    del v["customsettings"]
            if not v:
                continue
        out[k] = v
    return out


# light-state fields a readback can never show (`alert` is momentary): verified by the envelope only
_ACK_ONLY = frozenset({"alert"})


def _acked(addr: Address, body: Mapping[str, Any], envelope: Any) -> set[str]:
    """The `_ACK_ONLY` keys of `body` the envelope reports as `success` at EXACTLY `<addr>/<key>` with
    EXACTLY the value written (a success entry for `alert` that echoes another value
    is not our blink)."""
    base = canonical(addr).rstrip("/") + "/"
    want = {k: v for k, v in body.items() if k in _ACK_ONLY}
    got: set[str] = set()
    for item in envelope if isinstance(envelope, list) else []:
        ok = item.get("success") if isinstance(item, Mapping) else None
        if isinstance(ok, Mapping):
            got |= {k for k, v in want.items() if base + k in ok and ok[base + k] == v}
    return got


def unacknowledged(addr: Address, body: Mapping[str, Any], envelope: Any) -> list[str]:
    """The ack-only fields of a light-state write (`_ACK_ONLY`) the bridge's envelope does not report
    as `success` with the value written. Every other field is verified on readback (`verify`)."""
    if not (addr.cls is Class.lights and addr.subpath == ("state",)):
        return []
    got = _acked(addr, body, envelope)
    return sorted(k for k in body if k in _ACK_ONLY and k not in got)


def ack_only(addr: Address, mask: frozenset[str] | None) -> bool:
    """A light-state modify that writes no readback-verifiable field (its written mask is empty once
    `_ACK_ONLY` keys are left out: identify's `{alert: select}`). Such an op is `ok` ONLY on the
    bridge's success entry for it; `verify()`/a readback can never promote it, so recovery and a
    lost response leave it `unknown`, and its inverse touches nothing."""
    return addr.cls is Class.lights and addr.subpath == ("state",) and mask is not None and not mask


def ack_missing(addr: Address, body: Mapping[str, Any], mask: frozenset[str] | None, envelope: Any) -> bool:
    """True when the bridge's envelope does not prove the op's ack-only part: an ack-only field of
    the body has no success entry, or the op is `ack_only` and the envelope names none of its
    fields (an empty / unrelated envelope, or `None` = no envelope: a crash or a lost response).
    The ONE check every settlement site uses (`_one`, `_settle`, `_reconcile`)."""
    if unacknowledged(addr, body, envelope):
        return True
    if not ack_only(addr, mask):
        return False
    return not _acked(addr, body, envelope)


class _GateAborted(Exception):
    def __init__(self, cause: Exception) -> None:
        super().__init__(str(cause))
        self.cause = cause


class _Unsettled(Exception):
    """A create/delete whose response was lost and whose effect cannot be read back now."""

    def __init__(self, cause: BridgeError) -> None:
        super().__init__(str(cause))
        self.cause = cause


def _path(addr: Address) -> str:
    return canonical(addr)


@dataclass(frozen=True, slots=True)
class _PlanAdoptions:
    """`AdoptionIndex` = the store + the binding each adopt op of the plan being validated will record."""

    store: ReceiptStore
    bridge_id: str
    plan: Mapping[tuple[Class, str], ReceiptOp | None]

    def adoption(self, bridge_id: str, cls: Class, id: str) -> ReceiptOp | None:
        if bridge_id == self.bridge_id and (cls, id) in self.plan:
            return self.plan[(cls, id)]
        return self.store.adoption(bridge_id, cls, id)


def _adopt_matches(addr: Address, kind: OpKind, pre: Mapping[str, Any] | None,
                   post: Mapping[str, Any] | None, leg: AdoptLeg | None) -> bool:
    """Status alone cannot identify a foreign resource after an id was reused.

    All settlement paths require the same owner, stable pre-image and intended status
    legs as the ownership classifier. Metadata-only releases do not claim a live resource.
    """
    if post is None:
        return False
    op = ReceiptOp(addr, kind, pre, post, OpOutcome.ok, None, None, leg)
    return not adoption_legs(Resource(addr.cls, addr.id, post), op)


def _release_legs(live: Resource, cur: ReceiptOp, body: Mapping[str, Any]) -> None:
    """A release that WRITES `status` is a structural write on an adopted resource: refused unless the binding's
    legs other than `status` still hold (owner + pre-image). A metadata-only release writes nothing."""
    if not body:
        return
    failed = [x for x in adoption_legs(live, cur) if x != "status"]
    if failed:
        raise WriteRefused(Code.OWNERSHIP, "release_adopted_drift", f"{canonical(live.address)}: {failed}")


def _track_binding(held_now: dict[tuple[Class, str], ReceiptOp | None], done: ReceiptOp, store: ReceiptStore,
                   bridge_id: str) -> None:
    """Fold one verified op into the plan's binding overlay (the same rules the receipt projection applies)."""
    if done.outcome is not OpOutcome.ok:
        return
    k = (done.addr.cls, done.addr.id)
    if done.kind is OpKind.adopt:
        held_now[k] = done
    elif done.kind is OpKind.release:
        held_now[k] = None  # a delete is NOT folded in: within one plan a stale binding fails closed
    elif done.kind is OpKind.modify and done.addr.subpath == () and done.written and "status" in done.written:
        cur = held_now[k] if k in held_now else store.adoption(bridge_id, *k)
        st = (done.post_image or {}).get("status")
        if cur is not None and cur.adopt is not None and isinstance(st, str):
            held_now[k] = replace(cur, adopt=replace(cur.adopt, written_status=st))


def _intended(op: Op, live: Resource | None) -> ReceiptOp | None:
    if live is None:
        return None
    st = (op.body or {}).get("status", live.body.get("status"))
    owner = live.body.get("owner") if "owner" in live.body else None
    return ReceiptOp(op.addr, OpKind.adopt, dict(live.body), dict(live.body), OpOutcome.ok,
                     adopt=AdoptLeg(owner if isinstance(owner, str) else None, str(op.import_id),
                                    st if isinstance(st, str) and op.addr.cls in (Class.rules, Class.schedules)
                                    else None))


class BridgeWriter:
    """Owns the mutating session for ONE bridge. Build it with `BridgeWriter.open(...)`."""

    def __init__(self, reader: ReadOnlyBridgeClient, session: MutatingSession, journal: Journal,
                 store: ReceiptStore, allowlist: Allowlist, *, alert: AlertHook | None = None) -> None:
        if session.bridge_id != reader.bridge_id:
            raise ValueError("reader and session are for different bridges")
        self.bridge_id = reader.bridge_id
        self.reader = reader
        self._session = session
        self.journal = journal
        self.store = store
        self.allowlist = allowlist
        self._alert = alert or (lambda k, b, d: None)
        # lights driven by a live effect op on this bridge (set by the effects engine)
        self.driven_lights: Callable[[], frozenset[str]] = frozenset
        # held by every execute; a caller that must check-then-write atomically (the automation
        # backend's install-time cycle check) holds it across both
        self.lock = threading.RLock()
        # per open receipt, the `original_absent` GET evidence its releases recorded (read by `_finish`)
        self._absent_seen: dict[str, dict[str, Any]] = {}
        # the current `sched` generation token (`key:sched@<hmac8>`), "" when no sched key is held
        gens = session.sched_generations
        self.sched_generations = gens
        self.sched_token = ""
        n = store.roll_forward(journal)  # the projection always catches up with the journal first
        self.rolled_forward = n
        self.recovered = self._reconcile()  # then any plan a crash left half-done

    @classmethod
    def open(cls, ip: str, bridge_id: str, key_path: Path | str, *, journal: Path | str, db: Path | str,
             allowlist: Allowlist, ca_path: Path = DEFAULT_CA, port: int = 443, salt: bytes = b"",
             write_via: tuple[str, int, Path] | None = None, alert: AlertHook | None = None,
             sched_keys: Sequence[Path | str] = ()) -> BridgeWriter:
        """`write_via=(host, port, ca)` points the MUTATING session at a recording proxy. `sched_keys`: the
        `hue_bridge_ui#sched` key files, CURRENT generation first (a rekey holds old + new)."""
        sched = tuple(sched_keys)
        raws = [Path(p).read_text(encoding="utf-8").strip() for p in sched]
        labels = {hmac8(r, salt): "sched" for r in raws if r}
        if alert is None:
            reader = ReadOnlyBridgeClient(ip, bridge_id, key_path, ca_path=ca_path, port=port, salt=salt,
                                          labels=labels)
        else:
            reader = ReadOnlyBridgeClient(ip, bridge_id, key_path, ca_path=ca_path, port=port, salt=salt,
                                          labels=labels, alert=alert)
        reader.learn_aliases(raws)  # a cloud-minted sched key is stored by its app id (whitelist + command)
        if write_via is None:
            session = MutatingSession(reader, key_path, ca_path=ca_path, port=port, sched_keys=sched, salt=salt)
        else:
            host, pport, pca = write_via
            session = MutatingSession(reader, key_path, ca_path=pca, port=pport, host=host, sched_keys=sched,
                                      salt=salt)
        # the writer's own keys are refused at the persistence boundary, byte for byte
        forbid = frozenset({Path(key_path).read_text(encoding="utf-8").strip(), *raws} - {""})
        j = Journal(journal, lock=True, forbid=forbid)  # single instance per journal (writer + reconciler)
        try:
            w = cls(reader, session, j, ReceiptStore(db, forbid=forbid), allowlist, alert=alert)
            if raws and raws[0]:
                w.sched_token = f"key:sched@{hmac8(raws[0], salt)}"
            return w
        except BaseException:
            j.close()
            raise

    def _notify(self, kind: str, bridge: str, detail: str) -> None:
        """The one invocation of the alert callback: a raising notification backend is logged and
        swallowed, so it never replaces the write's own outcome (a WriteFailed, a closing receipt) with its error."""
        try:
            self._alert(kind, bridge, detail)
        except Exception as e:  # noqa: BLE001  delivery failure is logged, never propagated
            log.warning("alert %s delivery failed: %s", kind, type(e).__name__)

    def _check_interlock(self, plan: Plan, view: Mapping[tuple[Class, str], Resource]) -> None:
        """a write that touches a light driven by a LIVE effect op (`activating`, `running`,
        `reconnecting`) refuses `HOST_OP_ACTIVE`. Touching = a `lights/<N>/...` op, or a `groups/<N>/action` op
        whose group holds N (scene recall included). Restores never come here (`RestoreHandle`)."""
        driven = self.driven_lights()
        if not driven:
            return
        for op in plan.ops:
            a = op.addr
            hit: set[str] = set()
            if a.cls is Class.lights and not a.is_ref:
                hit = {a.id} & driven
            elif a.cls is Class.groups and not a.is_ref and a.subpath[:1] == ("action",):
                g = view.get((Class.groups, a.id))
                members = [str(x) for x in ((g.body.get("lights") or []) if g is not None else [])]
                if a.id == "0":
                    members = [k for (c, k) in view if c is Class.lights]
                hit = set(members) & driven
            if hit:
                raise WriteRefused(Code.HOST_OP_ACTIVE, "light_in_running_effect", ",".join(sorted(hit)))

    def close(self) -> None:
        self._session.close()
        self.reader.close()
        self.store.close()
        self.journal.close()

    # ------------------------------------------------------------------ crash recovery
    def _reconcile(self) -> list[Receipt]:
        """Finish every plan with an `intent` and no `write_log` (the process died mid-plan).

        Declared outcome per op, decided from the live bridge, never by re-sending:
          * outcome journaled                 -> that op, as journaled
          * intent only, create               -> look the resource up by the plan's tag;
                                                 found = `ok` (the POST landed), absent = not sent
          * intent only, modify               -> readback; recorded `ok` with the live post-image
                                                 (revert restores the pre-image either way)
          * intent only, delete               -> gone = `ok`, present = not sent
        Ops after the crash point are NOT replayed: the plan is closed as a partial receipt
        (`source_snapshot.recovered = true`), revertible like any other, and alerted.
        """
        out: list[Receipt] = []
        for rid, plan in sorted(pending_plans(self.journal).items()):
            meta = plan["meta"]
            ops: list[ReceiptOp] = []
            absent: dict[str, Any] = {}
            view: dict[tuple[Class, str], Resource] | None = None
            for i in sorted(plan["intents"]):
                intent = plan["intents"][i]
                outcome = plan["outcomes"].get(i)
                kind = OpKind(intent["kind"])
                cls = Class(intent["path"].strip("/").split("/")[0])
                if outcome is not None:
                    if outcome.get("rejected"):
                        # refused whole by the bridge (type 10) and journaled so before the backoff: nothing of
                        # this op landed, whatever the bridge shows now
                        continue
                    created_id = outcome.get("created_id")
                    if kind is OpKind.create:
                        addr = Address(cls, str(created_id)) if created_id is not None else \
                            Address(cls, str(intent.get("ref") or REF_PREFIX + "recovered"))
                    else:
                        addr = parse(intent["path"])
                    mask = _intent_mask(outcome)
                    if mask is None:
                        mask = _intent_mask(intent)
                    if mask is None and kind is OpKind.modify:
                        mask = written_mask(addr, intent.get("body"))
                    ops.append(ReceiptOp(addr, kind, intent["pre_image"], outcome["post_image"],
                                         OpOutcome(outcome["outcome"]), mask,
                                         intent.get("tag") if kind is OpKind.create else None,
                                         adopt_from_json(intent.get("adopt"))))
                    if intent.get("original_absent") and kind is OpKind.release:
                        absent[intent["path"]] = intent["original_absent"]  #
                    continue
                if kind in (OpKind.adopt, OpKind.release):
                    # intent only: the status write (if any) may or may not have landed. `ok` iff the live
                    # bridge shows it (or there was none to make), else `unknown`; never re-sent
                    addr = parse(intent["path"])
                    post = self._pre_image(addr)
                    body = intent.get("body") or {}
                    landed_ok = _adopt_matches(addr, kind, intent["pre_image"], post,
                                                adopt_from_json(intent.get("adopt")))
                    if intent.get("original_absent") and kind is OpKind.release and post is None:
                        # a release that observed the original absent wrote nothing; still absent
                        # on this read -> the binding ends (`ok`), exactly as the uninterrupted release
                        landed_ok = True
                        absent[intent["path"]] = intent["original_absent"]
                    verdict = OpOutcome.ok if landed_ok else OpOutcome.unknown
                    ops.append(ReceiptOp(addr, kind, intent["pre_image"], post, verdict,
                                         frozenset(intent.get("written") or ()), None,
                                         adopt_from_json(intent.get("adopt"))))
                    self._log(RecordKind.outcome, {"receipt_id": rid, "op": i, "outcome": verdict.value,
                                                   "post_image": post, "created_id": None, "recovered": True})
                    continue
                if kind is OpKind.create:
                    if view is None:
                        view = self._snapshot()
                    want = intent["tag"]
                    hits = [r for (c, _), r in view.items() if c is cls and tag_of(r) == want]
                    if len(hits) == 1:
                        post = self._pre_image(hits[0].address)
                        got = OpOutcome.lost_race if verify(kind, hits[0].address, intent.get("body"), post) \
                            else OpOutcome.ok
                        ops.append(ReceiptOp(hits[0].address, kind, None, post, got, None, want))
                        self._log(RecordKind.outcome, {"receipt_id": rid, "op": i, "outcome": got.value,
                                                       "post_image": post, "created_id": hits[0].id,
                                                       "recovered": True})
                    else:
                        # not on the bridge (yet), or ambiguous: the POST may still land. Keep the
                        # intent as an `unknown` op with its tag; `resolve_unknown` claims it later
                        #
                        if hits:
                            self._notify("recovery_ambiguous", self.bridge_id, f"{rid} op {i}: {len(hits)} tagged")
                        ops.append(ReceiptOp(Address(cls, str(intent.get("ref") or REF_PREFIX + "recovered")), kind,
                                             None, None, OpOutcome.unknown, None, want))
                        self._log(RecordKind.outcome, {"receipt_id": rid, "op": i, "outcome": "unknown",
                                                       "post_image": None, "created_id": None, "recovered": True})
                    continue
                addr = parse(intent["path"])
                live = self._read(addr.resource)
                if kind is OpKind.delete:
                    if live is None:
                        ops.append(ReceiptOp(addr, kind, intent["pre_image"], None, OpOutcome.ok))
                    continue
                post = self._pre_image(addr.resource) if live is not None else None
                # `ok` only if the live bridge shows what the op asked for on the fields it wrote;
                # anything else might be someone else's change and is never attributed to us. A
                # resource that is gone shows nothing: `unknown`
                body = intent.get("body") or {}
                mask = _intent_mask(intent)
                if mask is None:
                    mask = written_mask(addr, intent.get("body"))
                # no envelope after a crash: an ack-only op (a blink) is never promoted by a readback,
                # and an ack-only field in a mixed body is not proven either
                landed_ok = not ack_missing(addr, body, mask, None) \
                    and not verify(OpKind.modify, addr, body, post, recalled=self._recalled(body))
                verdict = OpOutcome.ok if landed_ok else OpOutcome.unknown
                ops.append(ReceiptOp(addr, kind, intent["pre_image"], post, verdict, mask))
                self._log(RecordKind.outcome, {"receipt_id": rid, "op": i, "outcome": verdict.value,
                                               "post_image": post, "created_id": None, "recovered": True})
            receipt = Receipt(rid, self.bridge_id, str(meta.get("automation_id", "recovered")), _now(),
                              str(meta.get("principal") or owner()), tuple(ops),
                              {**(meta.get("source_snapshot") or {}), "recovered": True,
                               **({"close_reason": "original_absent", "original_absent": absent} if absent else {}),
                               **({"cleanup_pending": True} if meta.get("cleanup_on_failure") else {})})
            self._log(RecordKind.write_log, {"receipt": receipt_to_json(receipt)})
            self._notify("wal_recovered", self.bridge_id, f"{rid}: {len(ops)} op(s) landed before the crash")
            out.append(receipt)
        out += self.resolve_unknown()
        return out

    def resolve_unknown(self) -> list[Receipt]:
        """Claim every `unknown` create of a closed receipt that the bridge now shows: a lost-response POST that landed later, or an acked create
        whose readback failed. Found by its tag -> the op becomes `ok` with its post-image, the
        receipt is re-journaled under the same id (the projection replaces it and records the
        creation), and it reverts like any other. Not found -> it stays `unknown`."""
        out: list[Receipt] = []
        view: dict[tuple[Class, str], Resource] | None = None
        for rid, bid, _ in self.store.all_rows():
            if bid != self.bridge_id:
                continue
            r = self.store.get(rid)
            if r is None or not any(o.kind is OpKind.create and o.outcome is OpOutcome.unknown and o.tag
                                    for o in r.ops):
                continue
            if view is None:
                view = self._snapshot()
            ops, resolved = list(r.ops), []
            for j, o in enumerate(ops):
                if not (o.kind is OpKind.create and o.outcome is OpOutcome.unknown and o.tag):
                    continue
                if o.addr.is_ref:  # the POST's answer was lost: the tag is all we have, look everywhere
                    hits = [x for (c, _), x in view.items() if c is o.addr.cls and tag_of(x) == o.tag]
                else:
                    # acknowledged at a concrete id (its readback failed): only THAT id can confirm it.
                    # A copy of the tag elsewhere is someone else's resource
                    at = view.get((o.addr.cls, o.addr.id))
                    hits = [at] if at is not None and tag_of(at) == o.tag else []
                if len(hits) != 1:
                    continue
                post = self._pre_image(hits[0].address)
                if post is None:
                    continue
                ops[j] = ReceiptOp(hits[0].address, OpKind.create, None, post, OpOutcome.ok, None, o.tag)
                resolved.append(j)
            if not resolved:
                continue
            new = Receipt(r.receipt_id, r.bridge_id, r.automation_id, r.created_at, r.principal, tuple(ops),
                          {**r.source_snapshot, "resolved": sorted({*r.source_snapshot.get("resolved", []),
                                                                   *resolved})})
            self._log(RecordKind.write_log, {"receipt": receipt_to_json(new)})
            self._notify("unknown_resolved", self.bridge_id, f"{rid}: op(s) {resolved} found on the bridge")
            out.append(new)
        return out

    def annotate(self, receipt_id: str, updates: Mapping[str, Any]) -> Receipt:
        """Merge `updates` into a closed receipt's `source_snapshot`. ONE `annotation` journal record
        whose projection updates the receipts row only: ops, images, outcomes and the `created`
        projection are untouched, so a create deleted since is never brought back.
        Used to CLEAR the automation backend's `cleanup_pending` marker, and to mark a
        crash-recovered install."""
        with self.lock:
            r = self.store.get(receipt_id)
            if r is None:
                raise KeyError(receipt_id)
            self._log(RecordKind.annotation, {"receipt_id": receipt_id, "updates": dict(updates)})
            new = self.store.get(receipt_id)
            assert new is not None
            return new

    # ------------------------------------------------------------------ reads
    def _snapshot(self) -> dict[tuple[Class, str], Resource]:
        full = bridge_read(self.reader.full)
        out: dict[tuple[Class, str], Resource] = {}
        for c in (Class.lights, Class.groups, Class.scenes, Class.rules, Class.schedules, Class.sensors,
                  Class.resourcelinks):
            for rid, body in (full.get(c.value) or {}).items():
                out[(c, str(rid))] = Resource(c, str(rid), body)
        return out

    def _read(self, addr: Address) -> dict[str, Any] | None:
        """The resource, or None ONLY when the bridge says it does not exist (error type 3)."""
        try:
            body = bridge_read(lambda: self.reader.get_class(f"{addr.cls.value}/{addr.id}"))
        except BridgeError as e:
            if '"type": 3' in str(e):
                return None
            raise
        return body if isinstance(body, dict) else None

    def _poison_referrers(self, plan: Plan, op: Op) -> Mapping[str, str]:
        """The foreign rules allowed to keep naming `op`'s resource as it is deleted: ONLY in a reap of an install,
        ONLY for a resource that install created (tag match), and ONLY the rules that install recorded in its PLAN
        (journaled with the plan's first intent, before the first create) as naming the id already. Returns
        referrer -> the identity recorded for it; the caller waives a live referrer only if its identity still
        matches (a rule replaced under the same id is not waived). Any other delete keeps the strict check."""
        rid = plan.source_snapshot.get("reaps")
        r = self.store.get(rid) if isinstance(rid, str) else None
        if r is None:
            return {}
        poisoned = r.source_snapshot.get("poisoned")
        names = poisoned.get(canonical(op.addr.resource)) if isinstance(poisoned, Mapping) else None
        if not isinstance(names, Mapping):
            return {}
        ours = any(landed_create(o) and o.addr.resource == op.addr.resource and recorded_tag(o) == op.expect_tag
                   for o in r.ops)
        return {str(k): str(v) for k, v in names.items()} if ours else {}

    def _recheck_referrers(self, plan: Plan, op: Op, addr: Address) -> None:
        """The delete's reverse-ref check again, on the bridge as it is NOW, just before the DELETE:
        `_validate` judged a snapshot, and a referrer may have been added, edited or replaced under
        the same id since. A waived (ID_POISONED) referrer must still carry the identity the install recorded."""
        live = self._snapshot()
        self._refuse_referrers(plan, op, addr, live, self.ctx(live), " at write time")

    def _refuse_referrers(self, plan: Plan, op: Op, addr: Address, state: Mapping[tuple[Class, str], Resource],
                          ctx: OwnershipContext, when: str = "") -> None:
        """Refuse deleting `addr` while anything in `state` still names it. A foreign referrer is waived ONLY when
        this is a reap of an install that recorded it as naming the id already (ID_POISONED) AND its identity still
        matches. One check for `_validate` (the plan's projected state) and the write-time recheck (live)."""
        stale = self._poison_referrers(plan, op)
        others = [x for k, x in state.items() if k != (addr.cls, addr.id)]
        try:
            hits = reverse_refs(addr, others)
        except RefsError as e:  # an unparseable resource: refused, so the receipt closes
            raise WriteRefused(Code.REFS, "refs_unparseable", f"{e}{when}") from None
        for referrer, ref in hits:
            if classify(referrer, ctx).ownership not in (Ownership.ours, Ownership.ours_pending):
                if poison_waived(stale, referrer):
                    continue  # this same rule named this id BEFORE our create took it (ID_POISONED reap)
                # another app's bundle linking ours: its own reason, naming that bundle
                raise WriteRefused(Code.OWNERSHIP, "reverse_ref_link" if ref.kind is RefKind.link else "reverse_ref",
                                   f"{referrer.cls.value}/{referrer.id} {ref.where} -> {canonical(addr)}{when}")
            # ours, but outside this plan (another automation): it would be
            # left referencing a deleted id that the bridge can hand to anyone
            raise WriteRefused(Code.DEPENDENCY, "dependency",
                               f"{referrer.cls.value}/{referrer.id} {ref.where} -> {canonical(addr)}{when}")

    def unsettled_import_plans(self, import_id: str) -> list[str]:
        """Receipt ids of this import's plans still open in the journal (an `_Unsettled` op: no receipt until
        the reconciler settles it on reopen)."""
        return sorted(rid for rid, p in pending_plans(self.journal).items()
                      if (p["meta"].get("source_snapshot") or {}).get("import_id") == import_id
                      or any((intent.get("adopt") or {}).get("import_id") == import_id
                             for intent in p["intents"].values()))

    def ctx(self, view: Mapping[tuple[Class, str], Resource]) -> OwnershipContext:
        return OwnershipContext(frozenset({self.reader.our_token}), self.store, self.bridge_id, MappingView(view),
                                adoptions=self.store)

    # ------------------------------------------------------------------ validation
    def _check_targets(self, res: Resource, ctx: OwnershipContext) -> None:
        try:
            viol = check_targets(res, ctx)
        except RefsError as e:
            raise WriteRefused(Code.REFS, "refs_unparseable", str(e)) from None
        for v in viol:
            live = ctx.view.get(v.ref.addr.resource)
            if v.ref.kind is RefKind.link and v.code == "OWNERSHIP":
                # a bundle links ours only (LINK_FOREIGN); a non-ours recycle:true target keeps its own
                # code, RECYCLE_TARGET (deleting the bundle could garbage-collect it)
                why = "recycle_target" if live is not None and live.body.get("recycle") is True else "link_foreign"
                raise WriteRefused(Code.OWNERSHIP, why, f"{v.ref.where} -> {canonical(v.ref.addr)}: {v.reason}")
            raise WriteRefused(Code(v.code) if v.code in Code.__members__ else Code.OWNERSHIP,
                               f"{v.ref.kind}_{v.code.lower()}", f"{v.ref.where} -> {canonical(v.ref.addr)}: {v.reason}")

    def _validate(self, plan: Plan, view: dict[tuple[Class, str], Resource], *, confirm: str | None,
                  internal_delete: bool) -> dict[int, str | None]:
        """Refuse the plan, or return its `device_config` ops (index -> the device `uniqueid` they are pinned to),
        which `_one` re-judges on the write-time read."""
        view = dict(view)  # advanced in place by status-carrying adopts/releases below; the caller's stays the read
        ctx = self.ctx(view)
        device_ops: dict[int, str | None] = {}
        plan_adoptions: dict[tuple[Class, str], ReceiptOp | None] = {}
        if any(op.kind in (OpKind.adopt, OpKind.release) for op in plan.ops):
            # Bindings become visible only AFTER their adopt/release op, never to an earlier modify/create.
            ctx = OwnershipContext(ctx.our_key_tokens, ctx.receipts, ctx.bridge_id, ctx.view, ctx.v2_mirrors,
                                   _PlanAdoptions(self.store, self.bridge_id, plan_adoptions))
        # the bridge as the plan leaves it BEFORE each op: a delete's dependencies are judged on that state, so a reference an earlier
        # op removed (restored, or its rule deleted) no longer blocks it, and a referrer deleted only
        # LATER in the plan still does (if that later delete failed, the referrer would be left
        # pointing at a freed id)
        after: dict[tuple[Class, str], Resource] = dict(view)
        pending: dict[str, Resource] = {}  # $ref symbol -> the plan's own (virtual) resource so far
        for i, op in enumerate(plan.ops):
            if i:
                _advance(after, plan.ops[i - 1])
            body = dict(op.body or {})
            if op.kind is OpKind.create:
                cls = op.addr.cls
                if not op.addr.is_ref or op.addr.subpath:
                    raise WriteRefused(Code.SHAPE, "create_needs_ref", canonical(op.addr))
                if cls not in _CREATABLE:
                    raise WriteRefused(Code.OWNERSHIP if cls in (Class.lights, Class.groups) else Code.SHAPE,
                                       "class_not_creatable", cls.value)
                extra = sorted(set(body) - _CREATE_KEYS[cls])
                if extra:
                    raise WriteRefused(Code.SHAPE, "body_keys", f"op {i}: {extra}")
                if cls is Class.sensors and body.get("type") not in _CLIP_MEMORY:
                    raise WriteRefused(Code.SHAPE, "sensor_type", str(body.get("type")))
                if cls is Class.resourcelinks:
                    bad = bundle_problems(body)
                    if bad:
                        raise WriteRefused(Code.SHAPE, "bundle_shape", f"op {i}: {'; '.join(bad)}")
                res = Resource(cls, op.addr.id, body)
                if cls is Class.schedules:  # shape + EMBED_REFUSED before anything parses the body
                    self._check_schedule(i, res, pending, ctx)
                _check_plan_refs(i, op, pending)
                if cls is Class.rules:
                    for v in check_compiled(res):
                        raise WriteRefused(Code.OWNERSHIP if v.code == "OWNERSHIP" else Code.SHAPE,
                                           f"compiled_{v.code.lower()}", v.reason)
                self._check_targets(res, ctx)
                if op.addr.id in pending:
                    raise WriteRefused(Code.SHAPE, "ref_redefined", op.addr.id)
                pending[op.addr.id] = res
                continue
            if op.kind in (OpKind.adopt, OpKind.release):
                self._validate_adopt(plan, i, op, view, self.ctx(view))
                plan_adoptions[(op.addr.cls, op.addr.id)] = _intended(op, view.get((op.addr.cls, op.addr.id))) \
                    if op.kind is OpKind.adopt else None
                if op.body:
                    # later ops of this plan see the status the adopt/release leaves
                    _advance(view, op)
                continue
            _check_plan_refs(i, op, pending)
            # a `$ref` modify is checked against the plan's own create body,
            # exactly as a concrete target is checked against the live one
            target = view.get((op.addr.cls, op.addr.id)) if not op.addr.is_ref else pending[op.addr.id]
            if op.addr.is_ref:
                own = Ownership.ours_pending
            elif target is None:
                raise WriteRefused(Code.MISSING, "target_missing", canonical(op.addr))
            else:
                own = classify(target, ctx).ownership
                if tag_of(target) != op.expect_tag:
                    # the id now holds another create (ours or not): never this op's resource
                    raise WriteRefused(Code.OWNERSHIP, "identity_mismatch",
                                       f"{canonical(op.addr)}: live tag {tag_of(target)} != {op.expect_tag}")
            method = "DELETE" if op.kind is OpKind.delete else "PUT"
            kind = write_kind(method, op.addr)
            if target is not None and is_device_config(own, method, op.addr, target.body):
                kind = WriteKind.device_config  # the writer, not `write_kind`, assigns it
            claim_stop = len(plan.ops) == 1 and own is Ownership.recovered_claim and op.kind is OpKind.modify and \
                op.addr.cls is Class.sensors and op.addr.subpath == ("state",) and body in ({"status": 0}, {"flag": False})
            if claim_stop:
                from hue_bridge_ui.core.sequence import recovered_sequence_stop
                want = f"stop recovered sequence sensors/{op.addr.id}"
                if confirm != want:
                    raise WriteRefused(Code.CONFIRM, "sequence_stop_needs_typed_confirmation", want)
                claim_stop = target is not None and (target.body.get("type") == "CLIPGenericFlag") == ("flag" in body) \
                    and recovered_sequence_stop(op.addr.id, target.body,
                    {rid: res.body for (cls, rid), res in view.items() if cls is Class.rules})
            if own is Ownership.adopted and op.kind is OpKind.modify:
                # a structural write of `status` only, field by field
                if not body or not all(permitted(own, kind, op.addr.subpath, cls=op.addr.cls, field=k) for k in body) \
                        or not all(body[k] in _ADOPT_STATUS for k in body):
                    raise WriteRefused(Code.OWNERSHIP, f"adopted_{kind.value}", f"{canonical(op.addr)}: {sorted(body)}")
            elif not claim_stop and not permitted(own, kind, op.addr.subpath, cls=op.addr.cls):
                raise WriteRefused(Code.OWNERSHIP, f"{own.value}_{kind.value}", canonical(op.addr))
            if kind is WriteKind.device_config:
                # every device_config op is a modify whose address and keys are rows
                why = None if op.kind is OpKind.modify else f"{op.kind.value} is not a device_config op"
                why = why or device_config_violation(op.addr, body, target.body if target is not None else {})
                if why is not None:
                    raise WriteRefused(Code.SHAPE, "device_config_key", f"op {i}: {why}")
                uid = _uniqueid(target.body if target is not None else {})
                if op.expect_uniqueid is not None and uid != op.expect_uniqueid:
                    raise WriteRefused(Code.OWNERSHIP, "identity_mismatch",
                                       f"{canonical(op.addr)}: uniqueid {uid} != {op.expect_uniqueid}")
                device_ops[i] = uid
                continue
            if op.kind is OpKind.delete:
                want = f"delete {canonical(op.addr.resource)}"
                if not internal_delete and confirm != want:
                    raise WriteRefused(Code.CONFIRM, "delete_needs_typed_confirmation", want)
                self._refuse_referrers(plan, op, op.addr, after, ctx)
                continue
            key = (op.addr.cls, op.addr.subpath)
            if own is Ownership.shared_unowned:
                allowed = _LIGHT_STATE_KEYS if op.addr.cls is Class.lights else _GROUP_ACTION_KEYS
            else:
                allowed = _STRUCTURAL_KEYS.get(key, frozenset())
            rel = sorted(k for k in body if k in _RELATIVE)
            if rel:
                # a relative write cannot be verified or reverted by value: refused at the write
                # boundary in v0.1. DirectControl never emits one.
                raise WriteRefused(Code.SHAPE, "relative_write", f"op {i}: {rel}")
            extra = sorted(set(body) - allowed)
            if not body or extra:
                raise WriteRefused(Code.SHAPE, "body_keys", f"op {i}: {extra or 'empty body'}")
            scene = body.get("scene")
            if scene is not None and str(scene).startswith(REF_PREFIX):
                # a scene created earlier in this plan; never another class
                made = pending.get(str(scene))
                if made is None:
                    raise WriteRefused(Code.OWNERSHIP, "ref_undefined", f"op {i} body.scene: {scene}")
                if made.cls is not Class.scenes:
                    raise WriteRefused(Code.OWNERSHIP, "ref_class_mismatch",
                                       f"op {i} body.scene: {scene} is a {made.cls.value}")
            elif scene is not None and (Class.scenes, str(scene)) not in view:
                raise WriteRefused(Code.MISSING, "scene_missing", str(scene))
            if target is not None and key == (Class.schedules, ()):
                merged = Resource(target.cls, target.id, {**target.body, **body})
                self._check_schedule(i, merged, pending, ctx, modify=body)
            if target is not None and key in ((Class.scenes, ()), (Class.rules, ())):
                merged = Resource(target.cls, target.id, {**target.body, **body})
                if op.addr.is_ref:
                    pending[op.addr.id] = merged
                if own is Ownership.adopted:
                    continue  # a status flip on a rule we do not own adds no reference
                if target.cls is Class.rules and body == _DISABLE_ONLY:
                    # a disable adds no reference and only removes what the rule can do: it is how
                    # `target_drift` neutralises a rule of ours whose target is no longer ours
                    # so the merged rule's (drifted) targets are not re-judged
                    continue
                if target.cls is Class.rules:
                    for v in check_compiled(merged):
                        raise WriteRefused(Code.OWNERSHIP if v.code == "OWNERSHIP" else Code.SHAPE,
                                           f"compiled_{v.code.lower()}", v.reason)
                self._check_targets(merged, ctx)
        return device_ops

    def _check_schedule(self, i: int, res: Resource, pending: Mapping[str, Resource], ctx: OwnershipContext,
                        modify: Mapping[str, Any] | None = None) -> None:
        """A schedule create, or the resource a schedule modify leaves: the compiled shape, a
        command target that is a memory sensor of ours (this plan's, or one that is `ours` live), and the
        EMBED_REFUSED scan of the body that will leave. Refusals change nothing."""
        body = dict(modify if modify is not None else res.body)
        bad = embed_violations(body, self.sched_generations)
        if bad:
            self._notify("EMBED_REFUSED", self.bridge_id, f"op {i}: {'; '.join(bad)}")
            raise WriteRefused(Code.EMBED_REFUSED, "embed_refused", f"op {i}: {'; '.join(bad)}")
        shape = {k: v for k, v in res.body.items() if k in SCHEDULE_CREATE_KEYS}
        for v in check_compiled_schedule(Resource(res.cls, res.id, shape)):
            raise WriteRefused(Code.OWNERSHIP if v.code == "OWNERSHIP" else Code.SHAPE, f"schedule_{v.code.lower()}",
                               f"op {i}: {v.reason}")
        sensor = next((r.addr for r in refs(res) if r.where == "command.address"), None)
        made = pending.get(sensor.id) if sensor is not None and sensor.is_ref else None
        live = ctx.view.get(sensor.resource) if sensor is not None and not sensor.is_ref else None
        typ = (made or live).body.get("type") if (made or live) is not None else None  # type: ignore[union-attr]
        if typ not in _CLIP_MEMORY or (live is not None and classify(live, ctx).ownership is not Ownership.ours):
            raise WriteRefused(Code.OWNERSHIP, "schedule_target", f"op {i}: the command must write a memory sensor "
                                                                 "of ours")
        # the command writes the field that sensor TYPE has: `status` on a GenericStatus,
        # `flag` on a GenericFlag; anything else lands fine and is rejected by the bridge at every fire
        cmd = body.get("command") if "command" in body else res.body.get("command")
        cbody = cmd.get("body") if isinstance(cmd, Mapping) else None
        if isinstance(cbody, Mapping) and set(cbody) != {_MEMORY_FIELD[str(typ)]}:
            raise WriteRefused(Code.SHAPE, "schedule_command_field", f"op {i}: a {typ} takes "
                                                                     f"{{{_MEMORY_FIELD[str(typ)]}}}, got {sorted(cbody)}")

    def _validate_adopt(self, plan: Plan, i: int, op: Op, view: Mapping[tuple[Class, str], Resource],
                        ctx: OwnershipContext) -> None:
        """An adopt op is bound to a `diffed` import record; its target,
        re-read live, is in that record's cluster set with the fingerprint the record holds. A release op
        ends a binding that exists. Either may carry `{status: enabled|disabled}` (rules, schedules only)."""
        addr = op.addr
        if addr.subpath or addr.is_ref:
            raise WriteRefused(Code.SHAPE, "adopt_shape", canonical(addr))
        body = dict(op.body or {})
        if body and (set(body) != {"status"} or body["status"] not in _ADOPT_STATUS
                     or addr.cls not in (Class.rules, Class.schedules)):
            raise WriteRefused(Code.OWNERSHIP, "adopted_structural", f"op {i} {canonical(addr)}: {sorted(body)}")
        live = view.get((addr.cls, addr.id))
        if live is None and op.kind is OpKind.release:
            # a missing original at release is an observation, not a refusal. Re-read once;
            # still absent -> the release ends the binding with no write (`_one_adopt` re-reads again)
            again = self._read(addr)
            live = None if again is None else Resource(addr.cls, addr.id, again)
        if live is None and op.kind is not OpKind.release:
            raise WriteRefused(Code.MISSING, "target_missing", canonical(addr))
        if op.kind is OpKind.release:
            cur = self.store.adoption(self.bridge_id, addr.cls, addr.id)
            if cur is None:
                raise WriteRefused(Code.OWNERSHIP, "not_adopted", canonical(addr))
            if cur.adopt is None or op.import_id != cur.adopt.import_id:
                raise WriteRefused(Code.OWNERSHIP, "release_import_mismatch", canonical(addr))
            if live is not None:
                _release_legs(live, cur, body)
            return
        assert live is not None
        rec = self.store.import_record(str(op.import_id))
        if rec is None:
            raise WriteRefused(Code.OWNERSHIP, "adopt_no_import_record", str(op.import_id))
        bid, state, record = rec
        if bid != self.bridge_id or state != "diffed":
            raise WriteRefused(Code.OWNERSHIP, "adopt_import_not_diffed", f"{op.import_id}: {state} on {bid}")
        key = canonical(addr)
        fps = record.get("fingerprints") or {}
        if key not in fps:
            raise WriteRefused(Code.OWNERSHIP, "adopt_not_in_cluster", f"{key} not in {op.import_id}")
        if adopt_fingerprint(live) != fps[key]:
            raise WriteRefused(Code.OWNERSHIP, "adopt_fingerprint", f"{key} changed since the diff")
        own = classify(live, ctx).ownership
        if own is not Ownership.foreign:
            raise WriteRefused(Code.OWNERSHIP, f"adopt_{own.value}", key)
        if (addr.cls, addr.id) in {(o.addr.cls, o.addr.id) for o in plan.ops[:i] if o.kind is OpKind.adopt}:
            raise WriteRefused(Code.SHAPE, "adopt_twice", key)

    def record_import(self, import_id: str, state: str, record: Mapping[str, Any]) -> None:
        """Journal an import record's state. A new record starts `diffed`; afterwards only
        diffed -> trial -> (restored | kept) and kept -> retired; diffed -> restored (abandoned) too."""
        if state not in IMPORT_STATES:
            raise WriteRefused(Code.SHAPE, "import_state", state)
        allowed = {None: {"diffed"}, "diffed": {"trial", "restored"}, "trial": {"restored", "kept"},
                   "kept": {"retired"}, "restored": set(), "retired": set()}
        with self.lock:
            cur = self.store.import_record(import_id)
            prev = None if cur is None else cur[1]
            if cur is not None and cur[0] != self.bridge_id:
                raise WriteRefused(Code.OWNERSHIP, "import_other_bridge", import_id)
            if state not in allowed[prev]:
                raise WriteRefused(Code.SHAPE, "import_transition", f"{import_id}: {prev} -> {state}")
            self._log(RecordKind.import_record, {"import_id": import_id, "bridge_id": self.bridge_id,
                                                 "state": state, "record": dict(record)})

    def _check_capacity(self, plan: Plan) -> None:
        delta: dict[str, int] = {}
        for op in plan.ops:
            if op.kind is OpKind.create:
                delta[op.addr.cls.value] = delta.get(op.addr.cls.value, 0) + 1
        if not delta:
            return
        caps = bridge_read(self.reader.capabilities)
        reserve = dict(RESERVE)
        exc = self._reserve_exception(plan)
        if exc is not None:
            reserve[exc[0]] = exc[1]
        for cls, d in delta.items():
            entry = caps.get(cls) if isinstance(caps, Mapping) else None
            avail = entry.get("available") if isinstance(entry, Mapping) else None
            if not isinstance(avail, int):
                raise WriteRefused(Code.CAPACITY, "capabilities_unknown", cls)
            if avail - d < reserve[cls]:
                raise WriteRefused(Code.CAPACITY, "under_reserve", f"{cls}: available {avail} - {d} < reserve "
                                                                     f"{reserve[cls]}")

    def _reserve_exception(self, plan: Plan) -> tuple[str, int] | None:
        """the lowered reserve, for the ONE import plan whose record holds the grant (`reserve_exception`)
        on the bridge names, while that record is `diffed` (its step-5 plan); never for any other plan."""
        try:
            exc = reserve_exceptions().get(self.bridge_id)
        except ValueError:
            return None  # a malformed setting grants nothing (the import flow refuses it with the reason)
        iid = plan.source_snapshot.get("import_id")
        if exc is None or not isinstance(iid, str):
            return None
        if not any(o.kind is OpKind.adopt and o.import_id == iid for o in plan.ops):
            return None  # only the step-5 plan (it adopts the cluster) carries the grant
        rec = self.store.import_record(iid)
        if rec is None or rec[1] != "diffed" or rec[2].get("reserve_exception") is not True:
            return None  # the record leaves `diffed` with its one plan: the exception cannot be used twice
        if self.unsettled_import_plans(iid) or any(
                (r := self.store.get(rid_)) is not None and r.source_snapshot.get("import_id") == iid
                for rid_, b, _ in self.store.all_rows() if b == self.bridge_id):
            return None  # a plan of this import already reached the journal (failed/recovered too): spent
        return exc

    # ------------------------------------------------------------------ journal
    def _log(self, kind: RecordKind, payload: Mapping[str, Any]) -> None:
        """Journal first (the record is durable), then project. `apply` refuses a record that is not
        the next after the projection head, so after an earlier failed apply the projection catches
        up from the journal here instead of skipping the gap. If it still
        cannot, the error propagates: the journal holds the record and the next open rolls forward."""
        rec = self.journal.append(kind, payload)
        if self.store.head[0] != rec.seq - 1:
            self.store.roll_forward(self.journal)
            return
        self.store.apply(rec)

    def _pre_image(self, addr: Address) -> dict[str, Any] | None:
        body = self._read(addr)
        if body is not None and addr.cls is Class.groups:
            members = {}
            for lid in body.get("lights") or []:
                lb = self._read(Address(Class.lights, str(lid)))
                if lb is not None:
                    members[str(lid)] = {"state": lb.get("state") or {}, **_ct_range_of(lb), **_gamut_of(lb)}
            body = {**body, "_members": members}
        return body

    # ------------------------------------------------------------------ execute
    def execute(self, plan: Plan, *, principal: str, confirm: str | None = None,
                allow: frozenset[OpOutcome] = STRICT, gate: Gate | None = None,
                after_create: AfterCreate | None = None, _internal_delete: bool = False) -> Receipt:
        """Run `plan`. STRICT by default: if any op's outcome is not `ok` and not in
        `allow`, the closed receipt is raised as `WriteUnverified` instead of returned."""
        with self.lock:
            return self._execute(plan, principal=principal, confirm=confirm, gate=gate, allow=allow,
                                 after_create=after_create, _internal_delete=_internal_delete)

    def _execute(self, plan: Plan, *, principal: str, confirm: str | None, gate: Gate | None,
                 allow: frozenset[OpOutcome], _internal_delete: bool,
                 after_create: AfterCreate | None = None) -> Receipt:
        if plan.bridge_id.upper() != self.bridge_id:
            raise WriteRefused(Code.OWNERSHIP, "plan_for_other_bridge", plan.bridge_id)
        self.allowlist.check_writable(self.bridge_id)
        if principal not in principals():
            raise WriteRefused(Code.OWNERSHIP, "unknown_principal", principal)
        if not plan.ops:
            raise WriteRefused(Code.SHAPE, "empty_plan")
        if any(o.kind in (OpKind.adopt, OpKind.release) for o in plan.ops):
            # adopt and its release are the owner's, on a bridge in BOTH fences (re-read now)
            if principal != owner():
                raise WriteRefused(Code.OWNERSHIP, "adopt_principal", principal)
            try:
                fence = import_bridges()
            except ValueError as e:
                raise WriteRefused(Code.OWNERSHIP, "import_fence_malformed", str(e)) from None
            if self.bridge_id not in fence:
                raise WriteRefused(Code.OWNERSHIP, "bridge_not_importable", self.bridge_id)
            # one import per plan: Restore/cleanup select a receipt by import, so a receipt
            # carrying legs of two imports would let one import's Restore release the other's originals
            iids = {o.import_id for o in plan.ops if o.kind in (OpKind.adopt, OpKind.release)}
            snap_iid = plan.source_snapshot.get("import_id")
            if len(iids) > 1 or (snap_iid is not None and iids != {snap_iid}):
                raise WriteRefused(Code.SHAPE, "plan_mixes_imports",
                                   ", ".join(sorted(str(x) for x in iids | {snap_iid} if x is not None)))
        view = self._snapshot()
        self._check_interlock(plan, view)
        device_ops = self._validate(plan, view, confirm=confirm, internal_delete=_internal_delete) or {}
        self._check_capacity(plan)

        rid = "rc_" + secrets.token_hex(8)
        meta = {"automation_id": plan.automation_id, "principal": principal,
                **({"confirmation": confirm} if confirm is not None and
                   confirm.startswith("stop recovered sequence sensors/") else {}),
                "source_snapshot": dict(plan.source_snapshot),
                **({"cleanup_on_failure": True} if plan.cleanup_on_failure else {})}
        created: dict[str, tuple[Class, str]] = {}
        tags: dict[str, str] = {}
        ops_done: list[ReceiptOp] = []
        # the bindings this plan's executed prefix made/ended/moved, seen by later ops' write-time
        # identity checks before the plan's receipt projects them
        held_now: dict[tuple[Class, str], ReceiptOp | None] = {}
        try:
            for i, op in enumerate(plan.ops):
                if gate is not None:
                    try:
                        gate(i, {k: (v, tags.get(k, "")) for k, (_, v) in created.items()})
                    except Exception as g:
                        raise _GateAborted(g) from None
                if len(plan.ops) == 1 and not op.addr.is_ref and op.kind is OpKind.modify and \
                        op.addr.cls is Class.sensors and op.addr.subpath == ("state",) and \
                        op.body in ({"status": 0}, {"flag": False}):
                    # rechecks shape and ownership after a caller gate, before sending (the flag stop too).
                    self._validate(plan, self._snapshot(), confirm=confirm, internal_delete=_internal_delete)
                if op.kind is OpKind.delete:
                    self._recheck_referrers(plan, op, Address(op.addr.cls, _resolved_id(op.addr, created)))
                done = self._one(rid, i, op, created, meta, tags, device=i in device_ops,
                                 uniqueid=device_ops.get(i), held_now=held_now)
                ops_done.append(done)
                _track_binding(held_now, done, self.store, self.bridge_id)
                if done.kind is OpKind.create and done.tag:
                    tags[op.addr.id] = done.tag
                if after_create is not None and landed_create(done):
                    try:
                        after_create(i, done.addr.id)
                    except Exception as g:
                        raise _GateAborted(g) from None
                if done.outcome is not OpOutcome.ok and done.outcome not in allow:
                    # STOP at the first op that did not verify: a later op may
                    # depend on it (a sensor is deleted only once the rule reading it is gone)
                    r = self._finish(rid, plan, principal, ops_done, failed=True)
                    self._notify("write_unverified", self.bridge_id, f"{rid} op {i} {canonical(done.addr)}: "
                                                                     f"{done.outcome.value}; stopped")
                    raise WriteUnverified(f"unverified: op {i} {canonical(done.addr)}: {done.outcome.value} "
                                          f"(stopped; {len(plan.ops) - i - 1} op(s) not sent)", rid, r)
        except _GateAborted as g:
            self._finish(rid, plan, principal, ops_done, failed=True)
            self._notify("write_failed", self.bridge_id, f"{rid} op {len(ops_done)}: gate: {g.cause}")
            raise WriteFailed(f"gate: {g.cause}", rid) from g.cause
        except _PartiallyApplied as p:
            ops_done.append(p.op)  # the rejected op's accepted effects stay revertible
            self._finish(rid, plan, principal, ops_done, failed=True)
            self._notify("write_failed", self.bridge_id, f"{rid} op {len(ops_done) - 1} (partially applied): {p.cause}")
            raise WriteFailed(str(p.cause), rid) from None
        except _Unsettled as u:
            self._notify("write_unsettled", self.bridge_id, f"{rid} op {len(ops_done)}: {u.cause}; reconciled on reopen")
            raise WriteFailed(f"{u.cause} (unsettled; reconciled when the writer is reopened)", rid) from None
        except (BridgeError, WriteRefused) as e:
            # BridgeRejected, or a transport/read error before anything of this op landed: the
            # plan still closes with a receipt of what did
            self._finish(rid, plan, principal, ops_done, failed=True)
            self._notify("write_failed", self.bridge_id, f"{rid} op {len(ops_done)}: {e}")
            raise WriteFailed(str(e), rid) from None
        return self._finish(rid, plan, principal, ops_done)

    def _one(self, rid: str, i: int, op: Op, created: dict[str, tuple[Class, str]],
             meta: Mapping[str, Any], tags: Mapping[str, str], *, device: bool = False,
             uniqueid: str | None = None,
             held_now: Mapping[tuple[Class, str], ReceiptOp | None] | None = None) -> ReceiptOp:
        if op.kind in (OpKind.adopt, OpKind.release):
            return self._one_adopt(rid, i, op, meta)
        body = _subst(dict(op.body or {}), {k: v for k, (_, v) in created.items()}) if op.body is not None else None
        tag: str | None = None
        if op.kind is OpKind.create:
            # one tag PER CREATE, derived from (receipt id, op index) and recorded on the receipt op
            # the tag, never the bridge id, says which create a resource is
            tag = tag_for(rid, i)
            cls = op.addr.cls
            assert body is not None
            if cls is Class.scenes:
                body["appdata"] = place_tag(cls, {}, tag)
                body.setdefault("recycle", False)
            else:
                body["name"] = place_tag(cls, str(body.get("name", "")), tag)
                body.setdefault("recycle", False)
            method, path, pre = "POST", f"/{cls.value}", None
            addr = op.addr
            if cls is Class.resourcelinks:
                self._recheck_bundle_targets(op, created, tags)
        else:
            addr = Address(op.addr.cls, _resolved_id(op.addr, created), op.addr.subpath)
            if op.kind is OpKind.modify and addr.cls in (Class.rules, Class.sensors, Class.schedules) \
                    and addr.subpath == () \
                    and body is not None and "name" in body:
                cur = self._read(addr) or {}
                t = tag_of(Resource(addr.cls, addr.id, cur))
                if t is not None and not (addr.cls is Class.sensors and str(cur.get("type", "")).startswith("ZLL")):
                    body["name"] = place_tag(addr.cls, str(body["name"]), t)  # a rename never drops our tag
            method = "DELETE" if op.kind is OpKind.delete else "PUT"
            path, pre = _path(addr), self._pre_image(addr)
            # a `$ref` target is the create earlier in this plan: its identity is the tag that create
            # was POSTed with. Any other target: the caller's `expect_tag` (None = "carries no tag")
            want = tags.get(op.addr.id) if op.addr.is_ref else op.expect_tag
            if tag_of(Resource(addr.cls, addr.id, pre or {})) != want:
                # re-checked on the fresh read, after any gate: the id may have
                # been handed to another create since `_validate`
                raise WriteRefused(Code.OWNERSHIP, "identity_mismatch",
                                   f"{canonical(addr)}: live tag != {want} at write time")
            if op.kind is OpKind.modify and not op.addr.is_ref:
                # an adopted resource carries no tag, so the pin above cannot tell it from an untagged
                # replacement: its binding's owner + pre-image legs are re-checked on this read
                k = (addr.cls, addr.id)
                held = held_now[k] if held_now is not None and k in held_now \
                    else self.store.adoption(self.bridge_id, addr.cls, addr.id)
                if held is not None and held.adopt is not None:
                    # a write to an adopted original is an import write: the import fence is
                    # re-read here, at write time, whatever else the plan holds
                    try:
                        fence = import_bridges()
                    except ValueError as e:
                        raise WriteRefused(Code.OWNERSHIP, "import_fence_malformed", str(e)) from None
                    if self.bridge_id not in fence:
                        raise WriteRefused(Code.OWNERSHIP, "bridge_not_importable", self.bridge_id)
                    whole = pre if addr.subpath == () else self._pre_image(addr.resource)
                    failed = adoption_legs(Resource(addr.cls, addr.id, dict(whole or {})), held)
                    if failed:
                        raise WriteRefused(Code.OWNERSHIP, "adopted_drift",
                                           f"{canonical(addr)}: {failed} at write time")
            if addr.cls is Class.groups and addr.subpath[:1] == ("action",) and addr.id != "0":
                # on the FRESH membership; a driven light may have joined since the snapshot
                hit = {str(x) for x in (pre or {}).get("lights") or []} & self.driven_lights()
                if hit:
                    raise WriteRefused(Code.HOST_OP_ACTIVE, "group_membership_changed", ",".join(sorted(hit)))
            if op.kind is OpKind.delete and addr.cls is Class.resourcelinks and addr.subpath == ():
                self._refuse_bundle_cascade(addr, pre or {})
            if device:
                # a device_config op is re-judged on THIS read: a device carries no tag,
                # so the identity pin above cannot tell a ZLL sensor from a foreign CLIP sensor that took its
                # id since `_validate`
                self._recheck_device(i, addr, body or {}, pre or {}, uniqueid)
                if op.expect_device_config is not None:
                    # the value the receipt recorded after our write, still live (through `verify`, the writer's one
                    # readback comparison: lights/N/config per sub-key, every other address exactly)
                    mismatch = verify(OpKind.modify, addr, op.expect_device_config, pre)
                    if mismatch:
                        raise WriteRefused(Code.DIVERGED, "device_config_mismatch",
                                           f"{canonical(addr)}: {mismatch} at write time")
        # a recall writes what the scene stores, on the scene's lights in this group: read it
        # BEFORE the write so the mask is known up front
        recalled = self._recalled(body) if op.kind is OpKind.modify and body is not None else None
        mask = written_mask(addr, body, recalled, (pre or {}).get("lights")) if op.kind is OpKind.modify else None
        intent: dict[str, Any] = {"receipt_id": rid, "op": i, "kind": op.kind.value, "method": method, "path": path,
                                  "body": body, "pre_image": pre, "tag": tag}
        if op.kind is OpKind.create:
            intent["ref"] = op.addr.id
        if mask is not None:
            intent["written"] = sorted(mask)
        if i == 0:
            intent["plan"] = dict(meta)
        self._log(RecordKind.intent, intent)
        self._recheck_at_send(rid, i, addr)
        try:
            out = self._send_device(method, path, body, lambda: self._still_as_read(addr, body or {}, pre or {}, op,
                                                                                  uniqueid), rid=rid, i=i,
                                    intent=intent) \
                if device else self._session.send(method, path, body)
        except EmbedRefused as e:  # refused before a byte left: nothing to settle
            self._notify("EMBED_REFUSED", self.bridge_id, f"{rid} op {i}: {e}")
            raise WriteRefused(Code.EMBED_REFUSED, "embed_refused", str(e)) from None
        except BridgeError as e:
            # BridgeRejected: an error envelope, part of the body may have landed. Anything else:
            # the response was lost (timeout, reset) after the bridge may have applied the whole
            # write. Either way settle the op from the live bridge.
            landed = self._settle(rid, i, op, addr, body, pre, tag, mask,
                                  envelope=e.body if isinstance(e, BridgeRejected) else None)
            if landed is not None:
                raise _PartiallyApplied(landed, e) from None
            raise
        if op.kind is OpKind.create:
            new_id = next((x["success"]["id"] for x in out if isinstance(x, dict) and "id" in x.get("success", {})),
                          None)
            if new_id is None:
                raise BridgeRejected(method, path, out)
            created[op.addr.id] = (op.addr.cls, str(new_id))
            addr = Address(op.addr.cls, str(new_id))
        try:
            post = None if op.kind is OpKind.delete else self._pre_image(addr.resource)
            still_there = op.kind is OpKind.delete and self._read(addr.resource) is not None
        except BridgeError as e:
            # the bridge acknowledged the write but the readback failed. A delete is claimed (its
            # envelope names it). A modify cannot be verified, and a create without its post-image
            # would classify as foreign to us: both `unknown`, the create keeping its tag so the
            # next reconcile re-reads it and claims it
            verdict = OpOutcome.ok if op.kind is OpKind.delete else OpOutcome.unknown
            self._log(RecordKind.outcome, {"receipt_id": rid, "op": i, "outcome": verdict.value, "post_image": None,
                                           "created_id": addr.id if op.kind is OpKind.create else None})
            raise _PartiallyApplied(ReceiptOp(addr, op.kind, pre, None, verdict, mask, tag), e) from None
        # EVERY op is verified on readback by the one `verify`: a create against the
        # body it POSTed, a modify at the bridge's tolerances,
        # a delete by absence. A competing change is never recorded as ours
        outcome = OpOutcome.ok
        if verify(op.kind, addr, body, {} if still_there else post, recalled=recalled):
            outcome = OpOutcome.lost_race
        elif op.kind is OpKind.modify and ack_missing(addr, body or {}, mask, out):
            # a field no readback can show (a light's `alert`): only the bridge's success entry
            # says it was taken. Without one the result is not known (identify)
            outcome = OpOutcome.unknown
            self._notify("write_unverified", self.bridge_id, f"{rid} op {i} {canonical(addr)}: no success entry")
        if outcome is OpOutcome.lost_race:
            self._notify("lost_race", self.bridge_id, f"{rid} op {i} {canonical(addr)}")
        self._log(RecordKind.outcome, {"receipt_id": rid, "op": i, "outcome": outcome.value, "post_image": post,
                                       "created_id": addr.id if op.kind is OpKind.create else None})
        return ReceiptOp(addr, op.kind, pre, post, outcome, mask, tag)

    def _recheck_at_send(self, rid: str, i: int, addr: Address) -> None:
        """The writer's re-read-before-act: AFTER the intent is durable and immediately before the send, the
        interlock is judged on what is live NOW. A `lights/<N>` op on a driven light, or a `groups/<N>/action` whose
        membership (one fresh resource GET) holds a driven light, refuses; the op settles as rejected."""
        hit: set[str] = set()
        if addr.cls is Class.lights and not addr.is_ref:
            hit = {addr.id} & self.driven_lights()
        if addr.cls is Class.groups and addr.subpath[:1] == ("action",) and addr.id != "0":
            live = self._read(addr.resource)
            hit = {str(x) for x in (live or {}).get("lights") or []} & self.driven_lights()
        if hit:
            self._log(RecordKind.outcome, {"receipt_id": rid, "op": i, "outcome": OpOutcome.unknown.value,
                                           "post_image": None, "rejected": True})
            raise WriteRefused(Code.HOST_OP_ACTIVE, "group_membership_changed" if addr.cls is Class.groups
                               else "light_in_running_effect", ",".join(sorted(hit)))

    def _recheck_bundle_targets(self, op: Op, created: Mapping[str, tuple[Class, str]],
                                tags: Mapping[str, str]) -> None:
        """Before the bundle POST, on a fresh read: every link is a create of THIS plan that
        landed and still carries the tag it was POSTed with. `_validate` saw only `$ref` ids; an id handed to another
        app between that create and this POST would otherwise be linked (LINK_FOREIGN)."""
        for x in (op.body or {}).get("links") or []:
            a = parse(str(x))
            if not a.is_ref or a.id not in created:
                raise WriteRefused(Code.OWNERSHIP, "link_foreign", f"bundle link {x}: not a create of this plan")
            cls, real = created[a.id]
            live = self._read(Address(cls, real)) or {}
            if tag_of(Resource(cls, real, live)) != tags.get(a.id):
                raise WriteRefused(Code.OWNERSHIP, "link_foreign",
                                   f"bundle link /{cls.value}/{real}: live tag != {tags.get(a.id)} at write time")

    def _refuse_bundle_cascade(self, addr: Address, live: Mapping[str, Any]) -> None:
        """Before deleting one of our bundles, on the write-time read: deleting a
        resourcelink garbage-collects every `recycle:true` target no other link holds (measured on a test bridge).
        Every live target must be ours (carries a Hue Bridge UI tag) and `recycle:false`; one another app added to the
        bundle since we created it refuses the delete (`bundle_cascade`) on every path: uninstall, cleanup, revert
        and forced revert alike. A dropped (deleted) target is no hazard."""
        for x in live.get("links") or []:
            try:
                a = parse(str(x))
            except AddressError:
                raise WriteRefused(Code.OWNERSHIP, "bundle_cascade", f"{canonical(addr)}: link {x!r} unparseable") \
                    from None
            target = self._read(a.resource)
            if target is None:
                continue
            if tag_of(Resource(a.cls, a.id, target)) is None or target.get("recycle") is not False:
                raise WriteRefused(Code.OWNERSHIP, "bundle_cascade",
                                   f"{canonical(addr)} links {canonical(a.resource)}, not ours or recycle:true; "
                                   f"deleting the bundle could garbage-collect it")

    def _send_device(self, method: str, path: str, body: Any, recheck: Callable[[], None], *, rid: str, i: int,
                     intent: Mapping[str, Any]) -> list[dict[str, Any]]:
        """A device_config PUT, resent while the bridge refuses ALL of it with error 10 (change in progress).
        Before each resend `recheck` re-reads the device and refuses (WriteRefused) when it is no longer what the
        op was judged on, so a value another app set during the backoff is never overwritten.
        Any other answer, or the last refusal once the bound is spent, goes to the caller unchanged.

        The journal says "refused whole, nothing applied" BEFORE the backoff: a
        `rejected` outcome, so a crash in the sleep or a failed recheck read reconciles the op as not applied, never
        from the bridge (which may show another app's value). The intent is journaled again before a resend, which
        re-arms the from-the-bridge reconcile for the PUT that may now land."""
        for delay in (*_RETRY_BUSY, None):
            try:
                return self._session.send(method, path, body)
            except BridgeError as e:
                if delay is None or not _busy_only(e):
                    raise
                self._log(RecordKind.outcome, {"receipt_id": rid, "op": i, "outcome": OpOutcome.unknown.value,
                                               "post_image": None, "created_id": None, "rejected": True})
                self._notify("device_busy", self.bridge_id, f"{method} {path}: change in progress; retry in {delay:g} s")
                time.sleep(delay)
                recheck()
                self._log(RecordKind.intent, intent)
        raise AssertionError("unreachable")

    def _still_as_read(self, addr: Address, body: Mapping[str, Any], pre: Mapping[str, Any], op: Op,
                       uniqueid: str | None) -> None:
        """The device on a fresh read is still the one, in the state, the op was judged on: the write-time
        checks again, and every field the body writes still equal to the pre-image recorded for it."""
        try:
            live = self._pre_image(addr) or {}
        except BridgeError as e:
            # every send so far was refused whole (type 10): nothing landed. A failed read here is a refusal, never a
            # lost PUT response to settle from the bridge
            raise WriteRefused(Code.DIVERGED, "device_recheck_unread",
                               f"{canonical(addr)}: device not read during the busy backoff ({e})") from None
        self._recheck_device(-1, addr, body, live, uniqueid)
        was, now = _node(pre, addr.subpath), _node(live, addr.subpath)
        moved = [k for k, v in body.items()
                 if (k == "startup" and isinstance(v, Mapping)
                     and any(_node(was, ("startup",)).get(s_) != _node(now, ("startup",)).get(s_) for s_ in v))
                 or (k != "startup" and was.get(k) != now.get(k))]
        if moved:
            raise WriteRefused(Code.DIVERGED, "device_config_mismatch",
                               f"{canonical(addr)}: {moved} changed during the busy backoff")

    def _recheck_device(self, i: int, addr: Address, body: Mapping[str, Any], live: Mapping[str, Any],
                        uniqueid: str | None) -> None:
        """`_validate`'s ownership × kind decision again, on the device as read just before the PUT.
        The same two predicates, so a target that stopped being a shared_unowned physical
        device (or whose type no longer carries these keys) is refused, never written."""
        own = classify(Resource(addr.cls, addr.id, dict(live)), self.ctx({})).ownership
        if not is_device_config(own, "PUT", addr, live):
            kind = write_kind("PUT", addr)
            raise WriteRefused(Code.OWNERSHIP, f"{own.value}_{kind.value}", f"{canonical(addr)} at write time")
        why = device_config_violation(addr, body, live)
        if why is not None:
            raise WriteRefused(Code.SHAPE, "device_config_key", f"op {i}: {why} at write time")
        if _uniqueid(live) != uniqueid:  # the same physical device `_validate` judged
            raise WriteRefused(Code.OWNERSHIP, "identity_mismatch",
                               f"{canonical(addr)}: uniqueid {_uniqueid(live)} != {uniqueid} at write time")

    def _one_adopt(self, rid: str, i: int, op: Op, meta: Mapping[str, Any]) -> ReceiptOp:
        """An adopt or release: record the binding (pre-image, owner, import id, the status left), writing
        `status` first when the op carries one. Verified by readback like every op."""
        addr = op.addr
        self.allowlist.check_writable(self.bridge_id)
        try:
            allowed = import_bridges()
        except ValueError as e:
            raise WriteRefused(Code.OWNERSHIP, "import_fence_malformed", str(e)) from None
        if self.bridge_id not in allowed:
            raise WriteRefused(Code.OWNERSHIP, "bridge_not_importable", self.bridge_id)
        pre = self._pre_image(addr)
        if pre is None and op.kind is OpKind.release:
            pre = self._pre_image(addr)  # one re-read before declaring the original absent
            if pre is None:
                return self._release_absent(rid, i, op, meta)
        if pre is None:
            raise WriteRefused(Code.MISSING, "target_missing", canonical(addr))
        body = dict(op.body) if op.body else None
        if op.kind is OpKind.adopt:
            if op.expect_status is not None and pre.get("status") != op.expect_status:
                raise WriteRefused(Code.DIVERGED, "adopt_status_changed", canonical(addr))
            rec = self.store.import_record(str(op.import_id))
            if rec is None or rec[0] != self.bridge_id or rec[1] != "diffed":
                raise WriteRefused(Code.OWNERSHIP, "adopt_import_not_diffed", str(op.import_id))
            fps = rec[2].get("fingerprints") or {}
            if adopt_fingerprint(Resource(addr.cls, addr.id, pre)) != fps.get(canonical(addr)):
                # re-checked on the fresh read just before the write: a change since `_validate` refuses
                raise WriteRefused(Code.OWNERSHIP, "adopt_fingerprint", f"{canonical(addr)} at write time")
            iid = str(op.import_id)
        else:
            cur = self.store.adoption(self.bridge_id, addr.cls, addr.id)
            if cur is None or cur.adopt is None:
                raise WriteRefused(Code.OWNERSHIP, "not_adopted", canonical(addr))
            if op.import_id != cur.adopt.import_id:
                raise WriteRefused(Code.OWNERSHIP, "release_import_mismatch", canonical(addr))
            _release_legs(Resource(addr.cls, addr.id, pre), cur, body or {})  # re-checked on the fresh read
            iid = cur.adopt.import_id
        has_status = addr.cls in (Class.rules, Class.schedules)
        status = (body or {}).get("status", pre.get("status")) if has_status else None
        owner = pre.get("owner") if "owner" in pre else None
        leg = AdoptLeg(owner if isinstance(owner, str) else None, iid, status if isinstance(status, str) else None)
        mask = frozenset({"status"}) if body else frozenset()
        intent: dict[str, Any] = {"receipt_id": rid, "op": i, "kind": op.kind.value, "method": "PUT" if body else "NONE",
                                  "path": _path(addr), "body": body, "pre_image": pre, "tag": None,
                                  "written": sorted(mask), "adopt": {"foreign_owner": leg.foreign_owner,
                                                                     "import_id": leg.import_id,
                                                                     "written_status": leg.written_status}}
        if i == 0:
            intent["plan"] = dict(meta)
        self._log(RecordKind.intent, intent)
        if body:
            self._recheck_at_send(rid, i, addr)  # adopt: re-read-before-act after the durable intent
            try:
                self._session.send("PUT", _path(addr), body)
            except BridgeError as e:
                landed = self._settle_adopt(rid, i, op, addr, body, pre, mask, leg)
                if landed is not None:
                    raise _PartiallyApplied(landed, e) from None
                raise
        try:
            post = self._pre_image(addr)
        except BridgeError as e:
            if body:
                # the status write may have landed: never close the plan without this op (the reconciler
                # settles the intent on reopen, `ok` iff the bridge shows it)
                raise _Unsettled(e) from None
            raise
        outcome = OpOutcome.ok if _adopt_matches(addr, op.kind, pre, post, leg) else OpOutcome.lost_race
        if outcome is OpOutcome.lost_race:
            self._notify("lost_race", self.bridge_id, f"{rid} op {i} {canonical(addr)}")
        self._log(RecordKind.outcome, {"receipt_id": rid, "op": i, "outcome": outcome.value, "post_image": post,
                                       "created_id": None})
        return ReceiptOp(addr, op.kind, pre, post, outcome, mask, None, leg)

    def _release_absent(self, rid: str, i: int, op: Op, meta: Mapping[str, Any]) -> ReceiptOp:
        """the adopted original is gone (two GETs answered "not available"). Nothing to restore, so no
        write: the intent records `original_absent` with that GET evidence, the outcome `ok` ends the binding. Release
        only: never re-adopts or re-creates anything."""
        addr = op.addr
        cur = self.store.adoption(self.bridge_id, addr.cls, addr.id)
        if cur is None or cur.adopt is None:
            raise WriteRefused(Code.OWNERSHIP, "not_adopted", canonical(addr))
        if op.import_id != cur.adopt.import_id:
            raise WriteRefused(Code.OWNERSHIP, "release_import_mismatch", canonical(addr))
        leg = AdoptLeg(cur.adopt.foreign_owner, cur.adopt.import_id, None)
        evidence = {"get": "absent", "reads": 2, "at": _now()}
        intent: dict[str, Any] = {"receipt_id": rid, "op": i, "kind": op.kind.value, "method": "NONE",
                                  "path": _path(addr), "body": None, "pre_image": None, "tag": None, "written": [],
                                  "original_absent": evidence,
                                  "adopt": {"foreign_owner": leg.foreign_owner, "import_id": leg.import_id,
                                            "written_status": None}}
        if i == 0:
            intent["plan"] = dict(meta)
        self._log(RecordKind.intent, intent)
        self._absent_seen.setdefault(rid, {})[_path(addr)] = evidence
        self._log(RecordKind.outcome, {"receipt_id": rid, "op": i, "outcome": OpOutcome.ok.value, "post_image": None,
                                       "created_id": None, "original_absent": True})
        self._notify("original_absent", self.bridge_id,
                     f"{rid} op {i} {canonical(addr)}: adopted original gone; binding of {leg.import_id} released")
        return ReceiptOp(addr, op.kind, None, None, OpOutcome.ok, frozenset(), None, leg)

    def _settle_adopt(self, rid: str, i: int, op: Op, addr: Address, body: Mapping[str, Any],
                      pre: Mapping[str, Any], mask: frozenset[str], leg: AdoptLeg) -> ReceiptOp | None:
        """A status write whose response was lost or rejected: `ok` iff the live bridge shows it, None if
        nothing changed, else `unknown` (never claimed). An unreadable bridge leaves the intent open
        (`_Unsettled`): the reconciler settles it on reopen, so a landed disable keeps a binding."""
        try:
            post = self._pre_image(addr)
        except BridgeError as e:
            raise _Unsettled(e) from None
        if _adopt_matches(addr, op.kind, pre, post, leg):
            outcome = OpOutcome.ok
        elif post is not None and post.get("status") == pre.get("status"):
            return None
        else:
            outcome = OpOutcome.unknown
        self._log(RecordKind.outcome, {"receipt_id": rid, "op": i, "outcome": outcome.value, "post_image": post,
                                       "created_id": None, "partial": True})
        return ReceiptOp(addr, op.kind, pre, post, outcome, mask, None, leg)

    def _recalled(self, body: Mapping[str, Any]) -> dict[str, Any] | None:
        """For a scene recall, the scene's `lightstates` (what the recall sets). None when this is
        not a recall, OR when what it sets cannot be read: the scene is gone, or carries no
        lightstates. None makes the mask the whole group and the readback a
        mismatch, so such a recall is never recorded `ok` with nothing to revert."""
        scene = body.get("scene")
        if scene is None:
            return None
        sc = self._read(Address(Class.scenes, str(scene)))
        ls = (sc or {}).get("lightstates")
        return dict(ls) if isinstance(ls, Mapping) and ls else None

    def _settle(self, rid: str, i: int, op: Op, addr: Address, body: Mapping[str, Any] | None,
                pre: Mapping[str, Any] | None, tag: str | None, mask: frozenset[str] | None, *,
                envelope: Any) -> ReceiptOp | None:
        """A write whose outcome the response did not tell us. Decide from the live bridge, never
        by re-sending. `envelope` is the bridge's error
        envelope (a rejected write); None = the response was lost.

          * modify: `ok` only where the live bridge shows exactly what the bridge ACCEPTED (lost
            response: the whole body; rejected: the `success` part of the envelope), with the
            mask narrowed to those fields. A change to anything else is not attributed to us:
            `unknown`. A rejected write that changed nothing: None.
          * create, rejected: the bridge said no -> None. Lost: found by its tag -> `ok`; not
            found (yet) -> `unknown` carrying the tag, so a later reconcile can claim it when
            the POST lands after this look
          * delete: gone -> `ok`; still there -> None
        """
        outcome = OpOutcome.ok
        post: Mapping[str, Any] | None
        try:
            if op.kind is OpKind.create:
                if envelope is not None:
                    return None
                hits = [r for (c, _), r in self._snapshot().items() if c is op.addr.cls and tag_of(r) == tag]
                if len(hits) != 1:
                    if hits:
                        self._notify("recovery_ambiguous", self.bridge_id, f"{rid} op {i}: {len(hits)} tagged")
                    self._log(RecordKind.outcome, {"receipt_id": rid, "op": i, "outcome": OpOutcome.unknown.value,
                                                   "post_image": None, "created_id": None, "partial": True})
                    return ReceiptOp(op.addr, op.kind, None, None, OpOutcome.unknown, None, tag)
                addr, post = hits[0].address, self._pre_image(hits[0].address)
                if verify(op.kind, addr, body, post):
                    outcome = OpOutcome.lost_race
            elif op.kind is OpKind.delete:
                post = None
                if self._read(addr.resource) is not None:
                    return None  # still there: the delete did not land
            else:
                post = self._pre_image(addr.resource)
                claimed = dict(body or {}) if envelope is None else accepted_body(addr, body or {}, envelope)
                if envelope is not None and claimed:
                    # a rejected write: the op wrote at most what the bridge accepted, whatever the verdict
                    # below (an unverified blink included). Never leave the whole-body mask
                    mask = written_mask(addr, claimed, self._recalled(claimed), (pre or {}).get("lights"))
                # an ack-only field (`alert`) never reads back: with no success entry for it (a lost
                # response has none) the op cannot be `ok`
                landed = bool(claimed) and not ack_missing(addr, claimed, mask, envelope) \
                    and not verify(OpKind.modify, addr, claimed, post, recalled=self._recalled(claimed))
                if landed:
                    pass  # `ok`, with the mask narrowed above
                elif envelope is not None and not claimed and not _changed(addr, body or {}, pre, post):
                    return None
                else:
                    outcome = OpOutcome.unknown
        except BridgeError as e:
            if op.kind is not OpKind.modify:
                # a create/delete we cannot look up: the plan stays open in the journal and the
                # reconciler settles it by tag / presence when the writer is next opened
                raise _Unsettled(e) from None
            outcome, post = OpOutcome.unknown, None
        self._log(RecordKind.outcome, {"receipt_id": rid, "op": i, "outcome": outcome.value, "post_image": post,
                                       "created_id": addr.id if op.kind is OpKind.create else None,
                                       "partial": True, **({} if mask is None else {"written": sorted(mask)})})
        return ReceiptOp(addr, op.kind, pre, post, outcome, mask, tag if op.kind is OpKind.create else None)

    def _finish(self, rid: str, plan: Plan, principal: str, ops: Sequence[ReceiptOp], *,
                failed: bool = False, extra: Mapping[str, Any] | None = None) -> Receipt:
        snap = {**plan.source_snapshot, **(extra or {})}
        absent = self._absent_seen.pop(rid, None)
        if absent:
            snap["close_reason"], snap["original_absent"] = "original_absent", absent
        if failed and plan.cleanup_on_failure:
            snap["cleanup_pending"] = True
        receipt = Receipt(rid, self.bridge_id, plan.automation_id, _now(), principal, tuple(ops), snap)
        self._log(RecordKind.write_log, {"receipt": receipt_to_json(receipt)})
        return receipt

    # ------------------------------------------------------------------ revert
    def preflight(self, receipt: Receipt) -> list[tuple[str, list[str]]]:
        """`[(canonical address, [diverged field paths])]` for every resource that diverged.

        Only the fields the receipt's ops WROTE are compared (`ReceiptOp.written`; a create or
        a pre-mask receipt = the whole resource), so a change someone else made to a field we
        never touched neither blocks the revert nor is overwritten by it."""
        view = self._snapshot()
        ours_rules = [Resource(o.addr.cls, o.addr.id, o.post_image) for o in receipt.ops
                      if o.addr.cls in (Class.rules, Class.schedules) and o.post_image is not None]
        mutated = self_mutated(ours_rules, MappingView(view))
        out: list[tuple[str, list[str]]] = []
        masks: dict[str, set[str] | None] = {}
        for op in receipt.ops:
            # a landed `lost_race` create is deleted by the inverse, so it is pre-flighted like an `ok`
            # one: a later edit of it refuses the revert
            if op.kind in (OpKind.adopt, OpKind.release) or (op.outcome is not OpOutcome.ok and not landed_create(op)):
                continue
            key = canonical(op.addr.resource)
            if key in masks and masks[key] is None:
                continue
            masks[key] = None if op.written is None else (masks.get(key) or set()) | set(op.written)
        seen: set[str] = set()
        for op in receipt.ops:
            if op.kind is OpKind.adopt:
                # the whole pre-image under the volatile base, `status` against
                # `written_status`, and the owner token: exactly the `adopted` decision arm's legs
                held = self.store.adoption(self.bridge_id, op.addr.cls, op.addr.id)
                if op.outcome is OpOutcome.ok and op.adopt is not None and held is not None \
                        and held.adopt is not None and held.adopt.import_id == op.adopt.import_id:
                    # a binding already released (or another import's now) is not this revert's to judge:
                    # `inverse` skips it too, so an interrupted Restore stays resumable
                    live_res = view.get((op.addr.cls, op.addr.id))
                    # an original gone out of band is an observation the release settles (re-read,
                    # `original_absent`, no write), never divergence
                    # judged against the projected binding: a verified status write since the adopt moved its
                    # expected status (the same stale `written_status` as `inverse`)
                    legs = [] if live_res is None else adoption_legs(live_res, held)
                    if legs:
                        out.append((canonical(op.addr.resource), legs))
                seen.add(canonical(op.addr.resource))
                continue
            if op.kind is OpKind.release:
                continue
            # a landed `lost_race` create is deleted by the inverse, so it is pre-flighted like an `ok`
            # one: a later edit of it refuses the revert
            if op.outcome is not OpOutcome.ok and not landed_create(op):
                continue
            res_addr = op.addr.resource
            key = canonical(res_addr)
            if key in seen:
                continue
            seen.add(key)
            post = receipt.post_image_of(res_addr)
            live_res = view.get((res_addr.cls, res_addr.id))
            live = dict(live_res.body) if live_res else None
            if post is not None:
                post = {k: v for k, v in post.items() if k != "_members"}
            if live is not None and res_addr.cls is Class.scenes:
                live = self._read(res_addr)  # lightstates only come back on the single-scene read
            ign = set(volatile_fields(Resource(res_addr.cls, res_addr.id, live or post or {}), Role.revert_preflight))
            ign |= {f for (a, f) in mutated if a == res_addr}
            diff = changed_paths(post, live, ign)
            if res_addr.cls is Class.schedules and post is not None and live is not None and rekeyed_only(post, live):
                diff = [d for d in diff if not d.startswith("command")]  # our own rotation
            mask = masks.get(key)
            if mask is not None and diff != ["<resource>"]:
                diff = [d for d in diff if any(d == m or d.startswith(m + ".") for m in mask)]
            if res_addr.cls in (Class.lights, Class.sensors) and post is not None and live is not None \
                    and any(o.addr.resource == res_addr and o.addr.subpath in ((), ("config",)) for o in receipt.ops) \
                    and post.get("uniqueid") != live.get("uniqueid") and "uniqueid" not in diff:
                # device_config: the settings go back only onto the SAME physical device; a
                # device re-paired at this id carries another uniqueid and gets no one else's pre-image
                diff.append("uniqueid")
            if diff:
                out.append((key, diff))
        # light `state.*` is volatile for the generic diff, but a light/group revert PUTs the
        # written fields of every captured light back: each must still show the post-image on
        # those fields, except a field one of this receipt's own rules
        # drives, and only that field
        # Per light: the LAST post-image, and the UNION of every op's written fields on it:
        # the inverse restores fields from every op, so every one is checked. `on`
        # is always checked, because the inverse always carries it. A recall
        # reaches only the scene's lights.
        last: dict[str, tuple[Mapping[str, Any], frozenset[str] | None]] = {}

        def note(lid: str, post_state: Mapping[str, Any], written: frozenset[str] | None) -> None:
            prev = last.get(lid)
            w = None if written is None else written | {"state.on"}
            last[lid] = (post_state, w if prev is None else _union(prev[1], w))
        for op in receipt.ops:
            if op.outcome is not OpOutcome.ok or op.post_image is None:
                continue
            if op.addr.cls is Class.lights and op.addr.subpath == ("state",):
                note(op.addr.id, op.post_image.get("state") or {}, op.written)
            elif op.addr.cls is Class.groups and op.addr.subpath == ("action",):
                for lid, m in (op.post_image.get("_members") or {}).items():
                    mm = member_mask(op.written, str(lid))
                    if mm is not None and not mm:
                        continue  # this op did not write this light
                    note(str(lid), (m or {}).get("state") or {}, mm)
        for lid, (post_state, written) in sorted(last.items()):
            laddr = Address(Class.lights, lid)
            live_res = view.get((Class.lights, lid))
            if live_res is None:
                out.append((canonical(laddr), ["<resource>"]))
                continue
            own = {f for (a, f) in mutated if a == laddr}
            a, b = drift_signature(post_state), drift_signature(live_res.body.get("state") or {})
            gamut = _gamut_of(live_res.body).get("gamut")
            drift = sorted(k for k in set(a) | set(b) if not _same_light_attr(k, a.get(k), b.get(k), gamut)
                           and (written is None or ignored(f"state.{k}", written))
                           and not ignored(f"state.{k}", own))
            if drift:
                out.append((canonical(laddr), [f"state.{k}" for k in drift]))
        return out

    def inverse(self, receipt: Receipt, *, include_unknown: bool = False,
                live: Callable[[Address], Any] | None = None) -> Plan:
        """The ops that undo this receipt: deletes for its creates, and for each modify the
        pre-image of exactly the fields it wrote (`ReceiptOp.written`), nothing else.

        `live` (a forced revert): device ops are pinned to the bridge as it is NOW, read once per
        address, then advanced by each earlier inverse op of this plan; a customsettings member
        the receipt never wrote is sent at that live value, never the post-image's.
        A written customsettings member removed from live refuses the entire inverse before execution: force
        overrides values, not exact-live-member-set authority."""
        inv: list[Op] = []
        sim: dict[str, dict[str, Any]] = {}

        def now(a: Address) -> dict[str, Any]:
            key = canonical(a)
            if key not in sim and live is not None:
                sim[key] = json.loads(json.dumps(_node(live(a.resource) or {}, a.subpath)))
            return sim.get(key, {})
        for op in reversed(receipt.ops):
            if op.kind is OpKind.adopt:
                # the revert of an adopt: restore `status` from the pre-image and end the binding
                if op.adopt is None or op.outcome not in (OpOutcome.ok, OpOutcome.lost_race) and not (
                        include_unknown and op.outcome is OpOutcome.unknown):
                    continue
                held = self.store.adoption(self.bridge_id, op.addr.cls, op.addr.id)
                if held is None or held.adopt is None or held.adopt.import_id != op.adopt.import_id:
                    continue  # never projected (lost_race/unknown), already released, or another import's
                was = (op.pre_image or {}).get("status")
                # the status the inverse plan REACHES here: the binding's status (moved by any verified
                # status write since the adopt), then the status each inverse op already planned
                # on this resource puts back
                reached = held.adopt.written_status
                for prior in inv:
                    if prior.kind is OpKind.modify and prior.addr == op.addr.resource \
                            and isinstance((prior.body or {}).get("status"), str):
                        reached = str((prior.body or {})["status"])
                # a FORCED inverse (`live`) never releases metadata-only: it
                # always writes the original status, whatever the rule holds when the release executes
                restore = {"status": was} if op.addr.cls in (Class.rules, Class.schedules) and isinstance(was, str) \
                    and (live is not None or was != reached) else None
                inv.append(Op(OpKind.release, op.addr.resource, restore, expect_tag=None,
                                  import_id=op.adopt.import_id))
                continue
            if op.kind is OpKind.release:
                continue
            if op.kind is OpKind.create:
                # a landed create (`ok`, or `lost_race` on its readback: it exists with its tag) is
                # deleted; `expect_tag` refuses it if the id now holds something else
                if not landed_create(op):
                    continue
                inv.append(Op(OpKind.delete, op.addr.resource, expect_tag=recorded_tag(op)))
                continue
            if op.outcome is not OpOutcome.ok and not (include_unknown and op.outcome is OpOutcome.unknown
                                                         and op.kind is OpKind.modify):
                continue
            pre = op.pre_image or {}
            a = op.addr
            mask = op.written
            # the inverse writes the resource the op wrote, bound by the tag it carried then:
            # a reused id is refused `identity_mismatch`, never restored
            was = tag_of(Resource(a.cls, a.id, op.pre_image or op.post_image or {}))
            if a.cls is Class.lights and a.subpath == ("state",):
                if ack_only(a, mask):
                    continue  # wrote no restorable field (a blink): undo must not touch on/off
                inv.append(Op(OpKind.modify, a, restore_state(pre.get("state") or {}, mask), expect_tag=was))
                continue
            if a.cls is Class.groups and a.subpath == ("action",):
                for lid, m in sorted((pre.get("_members") or {}).items()):
                    mm = member_mask(mask, str(lid))
                    if mm is not None and not mm:
                        continue  # a recall of a scene that does not cover this member
                    inv.append(Op(OpKind.modify, Address(Class.lights, lid, ("state",)),
                                  restore_state(m.get("state") or {}, mm), expect_tag=None))  # lights: no tag
                continue
            pre_node: Any = _node(pre, a.subpath)
            post_node: Any = _node(op.post_image or {}, a.subpath)
            prefix = "".join(f"{seg}." for seg in a.subpath)
            local = None if mask is None else {m[len(prefix):] for m in mask if m.startswith(prefix)}
            allowed = _STRUCTURAL_KEYS.get((a.cls, a.subpath), frozenset()) | \
                (_device_config_keys(a.cls, a.subpath, pre) or frozenset())
            dev = a.cls in (Class.lights, Class.sensors) and _device_config_keys(a.cls, a.subpath, pre) is not None
            cur = now(a) if dev and live is not None else None
            body: dict[str, Any] = {}
            for k in sorted(allowed):
                if k not in pre_node:
                    continue
                if k == "startup" and a.cls is Class.lights:
                    # device_config: put back exactly the startup sub-keys the op wrote, as they were
                    pre_st = pre_node[k] if isinstance(pre_node[k], Mapping) else {}
                    post_st = post_node.get(k) if isinstance(post_node.get(k), Mapping) else {}
                    parts = None if local is None else [x.split(".")[1:] for x in local if x.startswith("startup.")]
                    subs = None if parts is None else {p[0] for p in parts}
                    st = {s: v for s, v in pre_st.items() if (subs is None or s in subs) and post_st.get(s) != v}
                    cs_members = None if parts is None else {p[1] for p in parts if len(p) > 1 and p[0] == "customsettings"}
                    if cs_members and isinstance(pre_st.get("customsettings"), Mapping) \
                            and isinstance(post_st.get("customsettings"), Mapping):
                        # the object goes back whole (same member set): the members the op wrote at their
                        # pre value, every other member at the post value it was read at, or
                        # under `live` at the value it holds now
                        cur_cs = ((cur or {}).get(k) or {}).get("customsettings") if cur is not None else None
                        base = cur_cs if isinstance(cur_cs, Mapping) else post_st["customsettings"]
                        if cur is not None:
                            missing = sorted(cs_members - set(cur_cs if isinstance(cur_cs, Mapping) else {}))
                            if missing:
                                raise WriteRefused(Code.DIVERGED, "customsettings_member_removed",
                                                   f"{canonical(a)}: {missing}")
                        cs = {m: (pre_st["customsettings"][m] if m in cs_members else x) for m, x in base.items()}
                        st.pop("customsettings", None)
                        if cs != base:
                            st["customsettings"] = cs
                    if st:
                        body[k] = st
                    continue
                if k == "lightstates" and a.cls is Class.scenes:
                    lids = None if local is None else {x.split(".", 1)[1] for x in local if x.startswith("lightstates.")}
                    pre_ls = pre_node[k] if isinstance(pre_node[k], Mapping) else {}
                    post_ls = post_node.get(k) if isinstance(post_node.get(k), Mapping) else {}
                    ls = {lid: _scene_lightstate(st) for lid, st in pre_ls.items()
                          if (lids is None or lid in lids) and post_ls.get(lid) != st}
                    if ls:
                        body[k] = ls
                    continue
                if local is not None and k not in local:
                    continue
                if post_node.get(k) != pre_node[k]:
                    body[k] = pre_node[k]
            if body:
                # a value the op was last read at; none when its readback failed (`unknown`, forced revert):
                # the uniqueid pin and the typed force still apply
                expected = {k: ({s: post_node[k][s] for s in v} if k == "startup" else post_node[k])
                            for k, v in body.items()} if dev and op.post_image is not None else None
                if cur is not None:
                    # forced: what the bridge holds when THIS op runs, i.e. live advanced by the ops before it
                    expected = {k: ({s: cur[k][s] for s in v if s in cur[k]}
                                    if k == "startup" and isinstance(cur.get(k), Mapping) else cur.get(k))
                                for k, v in body.items()}
                    for k, v in body.items():
                        if k == "startup" and isinstance(cur.get(k), Mapping) and isinstance(v, Mapping):
                            cur[k] = {**cur[k], **v}
                        else:
                            cur[k] = v
                inv.append(Op(OpKind.modify, a, body, expect_tag=was,
                              expect_uniqueid=_uniqueid(op.pre_image or op.post_image or {}) if dev else None,
                              expect_device_config=expected))
        return Plan(receipt.bridge_id, f"revert:{receipt.receipt_id}", tuple(inv),
                    {"reverts": receipt.receipt_id})

    def revert(self, receipt_id: str, *, principal: str, force: bool = False,
               confirm: str | None = None, allow: frozenset[OpOutcome] = STRICT) -> Receipt:
        """Undo a receipt. Resolution, preflight, the inverse and its execution all run under the
        writer's lock: no write of ours lands between the preflight that judged
        the bridge and the inverse that acts on that judgement."""
        with self.lock:
            return self._revert(receipt_id, principal=principal, force=force, confirm=confirm, allow=allow)

    def _revert(self, receipt_id: str, *, principal: str, force: bool, confirm: str | None,
                allow: frozenset[OpOutcome]) -> Receipt:
        self.allowlist.check_writable(self.bridge_id)
        receipt = self.store.get(receipt_id)
        if receipt is None or receipt.bridge_id != self.bridge_id:
            raise WriteRefused(Code.MISSING, "no_such_receipt", receipt_id)
        if any(o.kind is OpKind.create and o.outcome is OpOutcome.unknown for o in receipt.ops):
            self.resolve_unknown()  # a create that has since landed is claimed before deciding
            receipt = self.store.get(receipt_id) or receipt
        receipt = self._not_yet_undone(receipt)
        if any(o.kind is OpKind.delete and o.outcome is OpOutcome.ok for o in receipt.ops):
            raise WriteRefused(Code.NOT_REVERTIBLE, "receipt_contains_delete", receipt_id)
        unknown = [canonical(o.addr) for o in receipt.ops if o.outcome is OpOutcome.unknown]
        if unknown and not (force and confirm == f"force {receipt_id}"):
            raise WriteRefused(Code.DIVERGED if not force else Code.CONFIRM, "receipt_outcome_unknown",
                               f"{receipt_id}: {unknown}; revert with force + 'force {receipt_id}'")
        diverged = self.preflight(receipt)
        if diverged:
            if not force:
                raise WriteRefused(Code.DIVERGED, "preflight_diverged", json.dumps(diverged)[:500])
            if confirm != f"force {receipt_id}":
                raise WriteRefused(Code.CONFIRM, "force_needs_typed_confirmation", f"force {receipt_id}")
            self._notify("revert_forced", self.bridge_id, f"{receipt_id}: {json.dumps(diverged)[:500]}")
        # a forced revert overrides what the bridge shows NOW: its device ops are pinned to that, read here under the
        # lock, never to the receipt's post-image a diverged device no longer holds
        forced = force and bool(diverged or unknown)
        plan = self.inverse(receipt, include_unknown=bool(unknown), live=self._pre_image if forced else None)
        plan = self._absent_original_creates(receipt, plan)
        if not plan.ops:
            raise WriteRefused(Code.SHAPE, "nothing_to_revert", receipt_id)
        return self.execute(plan, principal=principal, allow=allow, _internal_delete=True)

    def _absent_original_creates(self, receipt: Receipt, plan: Plan) -> Plan:
        """a revert that releases an adopted original gone from the bridge deletes only the receipt's
        creates that pass the identity triple on a fresh read: owner == our key (owner-bearing classes), the name
        carries the ha: tag the create recorded, and the id is this receipt's create (the `created` projection
        names this receipt). Anything failing the triple is retained (never deleted) and surfaced; a create
        already gone needs no delete. Any other revert is unchanged."""
        held = {(o.addr.cls, o.addr.id) for o in plan.ops if o.kind is OpKind.release}
        if not held:
            return plan
        view = self._snapshot()
        if all(k in view for k in held):
            return plan
        recorded = {(o.addr.cls, o.addr.id): recorded_tag(o) for o in receipt.ops if landed_create(o)}
        keep: list[Op] = []
        retained: list[dict[str, Any]] = []
        for op in plan.ops:
            k = (op.addr.cls, op.addr.id)
            if op.kind is not OpKind.delete or k not in recorded:
                keep.append(op)
                continue
            live = view.get(k)
            if live is None:
                continue  # already gone: nothing of ours left to remove
            owner = live.body.get("owner")
            failed = [n for n, ok in (
                ("owner", op.addr.cls not in OWNER_BEARING or (isinstance(owner, str) and owner == self.reader.our_token)),
                ("tag", recorded[k] is not None and tag_of(live) == recorded[k]),
                ("receipt", getattr(self.store.lookup(self.bridge_id, op.addr.cls, op.addr.id), "receipt_id", None)
                 == receipt.receipt_id)) if not ok]
            if failed:
                retained.append({"path": canonical(op.addr), "failed": failed})
                continue
            keep.append(op)
        # what a retained resource still names stays too (its delete would be refused mid-plan by the referrer and
        # bundle-cascade guards, or leave it pointing at a freed id); unparseable -> retain every create (fail closed)
        names: set[tuple[Class, str]] = set()
        todo = [view[parse(x["path"]).cls, parse(x["path"]).id] for x in retained]
        while todo:
            res = todo.pop()
            try:
                hit = {(r.addr.cls, r.addr.id) for r in refs(res)}
            except RefsError:
                hit = set(recorded)
            for k in hit - names:
                names.add(k)
                if k in view and k in recorded:
                    todo.append(view[k])
        held_back = [o for o in keep if o.kind is OpKind.delete and (o.addr.cls, o.addr.id) in names]
        retained += [{"path": canonical(o.addr), "failed": ["referenced_by_retained"]} for o in held_back]
        keep = [o for o in keep if o not in held_back]
        if retained:
            self._notify("revert_retained", self.bridge_id,
                         f"{receipt.receipt_id}: {json.dumps(retained)[:500]} kept (identity triple failed)")
        return Plan(plan.bridge_id, plan.automation_id, tuple(keep),
                    {**plan.source_snapshot, **({"retained": retained} if retained else {})})

    # ------------------------------------------------------------------ foreign_delete
    def foreign_delete(self, batch_id: str, rows: Sequence[Row], *, principal: str, fence: Callable[[], None],
                       meta: Mapping[str, Any], kept: Callable[[], frozenset[Address]] = frozenset) -> Receipt:
        """The one foreign-delete write path. Callable only from the `hue_bridge_ui.cleanup` door (which owns the
        stored list, digest, confirmation and fences); every DELETE here carries a `CleanupProof` from
        `core.cleanup.recheck()` and passes `permits(..., foreign_delete, proof=...)`.

        Batch level, before the first DELETE: every row re-checked on one read; any failure closes an
        `aborted` receipt with 0 deletes. Item level, before each DELETE: a fresh read, the same re-check
        over the rows not yet deleted, the permission cell, `fence()` (both fences re-read), a WAL intent,
        the DELETE, a readback (gone = `ok`). A lost response is settled by readback (gone = `ok`, else
        `unknown`); any failure stops the batch: `partial(k/N)`. One-way: the receipt holds each item's
        tokenised pre-image for manual re-creation and `revert` refuses it (`receipt_contains_delete`)."""
        caller = sys._getframe(1).f_globals.get("__name__", "")
        if not (caller == _DOOR or caller.startswith(_DOOR + ".")):
            raise TypeError(f"foreign_delete is the {_DOOR} door's alone (caller {caller!r})")
        with self.lock:
            return self._foreign_delete(batch_id, rows, principal=principal, fence=fence, meta=meta, kept=kept)

    def _foreign_delete(self, batch_id: str, rows: Sequence[Row], *, principal: str, fence: Callable[[], None],
                        meta: Mapping[str, Any], kept: Callable[[], frozenset[Address]]) -> Receipt:
        if principal != owner():
            raise WriteRefused(Code.OWNERSHIP, "foreign_delete_principal", principal)
        if not rows or len(rows) > FOREIGN_DELETE_CAP:
            raise WriteRefused(Code.SHAPE, "batch_size", f"{len(rows)} rows (1..{FOREIGN_DELETE_CAP})")
        if any(r.bridge_id != self.bridge_id for r in rows):
            raise WriteRefused(Code.OWNERSHIP, "plan_for_other_bridge", batch_id)
        fence()
        self.allowlist.check_writable(self.bridge_id)
        if self._batch_executed(batch_id, rows, meta):  # a batch id is consumed by its first execute
            raise WriteRefused(Code.CONFIRM, "batch_already_executed", batch_id)
        plan = Plan(self.bridge_id, f"foreign_delete:{batch_id}", (), {**meta, "foreign_delete": batch_id})
        view = self._snapshot()
        own = self._owner_of(view)
        try:
            for row in rows:
                cleanup.recheck(row, batch_id, rows, view, own, kept())
            # referrer before referent on the live bridge, not class order
            rows = cleanup.order(rows, view)
        except (cleanup.RecheckFailed, cleanup.OrderCycle) as e:
            reason = e.reason if isinstance(e, cleanup.RecheckFailed) else "cycle"
            r = self._finish("fd_" + secrets.token_hex(8), plan, principal, (), failed=True,
                             extra={"state": "aborted", "aborted": str(e), "total": len(rows)})
            self._notify("foreign_delete_aborted", self.bridge_id, f"{r.receipt_id} {batch_id}: {e}")
            raise WriteRefused(Code.DIVERGED, f"recheck_{reason}", f"{e} (batch aborted, 0 deleted; "
                                                                    f"receipt {r.receipt_id})") from None
        rid = "fd_" + secrets.token_hex(8)
        pending = list(rows)
        done: list[ReceiptOp] = []
        stop: str | None = None
        op = 0  # journal op index: a link row journals each cascade victim as an op of its own
        by_addr = {r.address: r for r in rows}
        for i, row in enumerate(rows):
            if row not in pending:
                continue  # a cascade victim, settled with its link by readback
            try:
                view = self._snapshot()
                own = self._owner_of(view)
                # `kept` read after this item's fresh read: a record released mid-batch refuses it
                proof = cleanup.recheck(row, batch_id, pending, view, own, kept(), item=True)
                live = view[(row.cls, row.id)]
                if not permitted(own(live), WriteKind.foreign_delete, (), cls=row.cls, proof=proof,
                                 target=row.address, bridge_id=self.bridge_id):
                    raise WriteRefused(Code.OWNERSHIP, "foreign_delete_not_permitted", canonical(row.address))
            except (cleanup.RecheckFailed, WriteRefused, ValueError, BridgeError) as e:
                stop = f"item {i} {canonical(row.address)}: {e}"
                break
            # what this DELETE garbage-collects; recheck proved every victim is a pending row of this batch
            victims = [by_addr[a] for a in sorted(cleanup.cascade_set(row.address, view), key=canonical)]
            pre = dict(live.body)
            intent: dict[str, Any] = {"receipt_id": rid, "op": op, "kind": OpKind.delete.value, "method": "DELETE",
                                      "path": canonical(row.address), "body": None, "pre_image": pre, "tag": None,
                                      "predicate": row.predicate.value, "fingerprint": row.fingerprint}
            if op == 0:
                intent["plan"] = {"automation_id": plan.automation_id, "principal": principal,
                                  "source_snapshot": dict(plan.source_snapshot)}
            self._log(RecordKind.intent, intent)
            link_op = op
            op += 1
            # each victim's pre-image journaled BEFORE the link's DELETE, as an intent of its own (method CASCADE:
            # never a DELETE permit; the proxy permits a victim only through its link)
            victim_ops: list[tuple[int, Row, dict[str, Any]]] = []
            for v in victims:
                vpre = dict(view[(v.cls, v.id)].body)
                self._log(RecordKind.intent, {"receipt_id": rid, "op": op, "kind": OpKind.delete.value,
                                              "method": "CASCADE", "path": canonical(v.address), "body": None,
                                              "pre_image": vpre, "tag": None, "predicate": v.predicate.value,
                                              "fingerprint": v.fingerprint, "cascade_of": canonical(row.address),
                                              "parent_op": link_op})
                victim_ops.append((op, v, vpre))
                op += 1
            try:
                fence()
                self.allowlist.check_writable(self.bridge_id)
            except WriteRefused as e:
                stop = f"item {i} {canonical(row.address)}: {e}"
                break
            try:
                self._session.send("DELETE", canonical(row.address))
                lost: BridgeError | None = None
            except BridgeError as e:
                lost = e
            try:
                gone = self._read(row.address) is None
            except BridgeError:
                gone = False
            outcome = OpOutcome.ok if gone else OpOutcome.unknown
            self._log(RecordKind.outcome, {"receipt_id": rid, "op": link_op, "outcome": outcome.value,
                                           "post_image": None, "created_id": None,
                                           **({"lost": str(lost)} if lost is not None else {})})
            done.append(ReceiptOp(row.address, OpKind.delete, pre, None, outcome))
            if not gone:
                stop = f"item {i} {canonical(row.address)}: {lost or 'still present after DELETE'}"
            else:
                pending.remove(row)
            # settle each victim by readback: absent = ok (cascade), present = the bridge did not cascade what it
            # advertised, and the batch stops
            for vop, v, vpre in victim_ops:
                try:
                    vgone = self._read(v.address) is None
                except BridgeError:
                    vgone = False
                self._log(RecordKind.outcome, {"receipt_id": rid, "op": vop,
                                               "outcome": (OpOutcome.ok if vgone else OpOutcome.unknown).value,
                                               "post_image": None, "created_id": None, "cascade": canonical(row.address)})
                done.append(ReceiptOp(v.address, OpKind.delete, vpre, None,
                                      OpOutcome.ok if vgone else OpOutcome.unknown))
                if vgone:
                    pending.remove(v)
                elif stop is None:
                    stop = f"item {i} {canonical(row.address)}: cascade victim {canonical(v.address)} still present"
            if stop is not None:
                break
        k = sum(o.outcome is OpOutcome.ok for o in done)
        state = "complete" if stop is None else f"partial({k}/{len(rows)})"
        receipt = self._finish(rid, plan, principal, done, failed=stop is not None,
                               extra={"state": state, "total": len(rows), **({"stopped": stop} if stop else {})})
        if stop is not None:
            self._notify("foreign_delete_partial", self.bridge_id, f"{rid} {batch_id}: {state}; {stop}")
        return receipt

    def _batch_executed(self, batch_id: str, rows: Sequence[Row], meta: Mapping[str, Any]) -> bool:
        """WAL is authoritative even when SQLite projection failed. A list row consumed in any selection may
        not be retried under another digest; disjoint selections remain valid. Intent-bearing attempts consume
        their authorization even after recovery; preflight-only aborts do not."""
        selected = {canonical(r.address) for r in rows}
        for rec in self.journal.records():
            p = rec.payload
            if rec.kind is RecordKind.intent:
                source = (p.get("plan") or {}).get("source_snapshot") or {}
            elif rec.kind is RecordKind.write_log:
                receipt = p.get("receipt") or {}
                if receipt.get("bridge_id") != self.bridge_id:
                    continue
                source = receipt.get("source_snapshot") or {}
                if source.get("state") == "aborted":
                    continue
            else:
                continue
            if source.get("foreign_delete") == batch_id:
                return True
            if meta.get("list_id") and source.get("list_id") == meta["list_id"]:
                consumed = {f"/{r['cls']}/{r['id']}" for r in source.get("rows", [])}
                if selected & consumed:
                    return True
        return False

    def _owner_of(self, view: Mapping[tuple[Class, str], Resource]) -> Callable[[Resource], Ownership]:
        ctx = self.ctx(view)
        return lambda res: classify(res, ctx).ownership

    def _not_yet_undone(self, receipt: Receipt) -> Receipt:
        """`receipt` without the creates an earlier, PARTIAL revert of it already deleted:
        a retry resumes where the failed one stopped instead of pre-flighting a deleted
        resource as divergence. A create counts as undone only by a journaled `ok` delete of a revert
        of THIS receipt, at its address, whose pre-image carried its recorded tag: never by absence,
        and never by id alone (the id may have been reused since). The rest keeps every check."""
        undone: set[tuple[str, str | None]] = set()
        for rid, bid, _ in self.store.all_rows():
            x = self.store.get(rid) if bid == self.bridge_id else None
            if x is None or x.source_snapshot.get("reverts") != receipt.receipt_id:
                continue
            undone |= {(canonical(o.addr.resource), tag_of(Resource(o.addr.cls, o.addr.id, o.pre_image or {})))
                       for o in x.ops if o.kind is OpKind.delete and o.outcome is OpOutcome.ok}
        if not undone:
            return receipt
        keep = tuple(o for o in receipt.ops if not (landed_create(o) and
                                                    (canonical(o.addr.resource), recorded_tag(o)) in undone))
        return Receipt(receipt.receipt_id, receipt.bridge_id, receipt.automation_id, receipt.created_at,
                       receipt.principal, keep, receipt.source_snapshot)


_STATE_FIELDS = ("on", "bri", "ct", "xy", "hue", "sat")


def _node(body: Any, subpath: Sequence[str]) -> Any:
    for seg in subpath:
        body = body.get(seg, {}) if isinstance(body, Mapping) else {}
    return body if isinstance(body, Mapping) else {}


# The bridge quantises xy into the bulb's gamut: [0.5, 0.41] reads back [0.4999, 0.4099]
# (measured on a test bridge's light 8, 2026-10-27). A competing colour change is orders of magnitude larger.
_XY_TOL = 5e-4


def _same(a: Any, b: Any, *, tol: float = _XY_TOL) -> bool:
    """Equality with a numeric tolerance (default: xy quantisation). Ints compare exactly enough:
    any int difference is >= 1 > tol."""
    if isinstance(a, bool) or isinstance(b, bool):
        return a is b
    if isinstance(a, (int, float)) and isinstance(b, (int, float)):
        return abs(a - b) <= tol
    if isinstance(a, Mapping) and isinstance(b, Mapping):
        return set(a) == set(b) and all(_same(a[k], b[k], tol=tol) for k in a)
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_same(x, y, tol=tol) for x, y in zip(a, b, strict=True))
    return bool(a == b)


def gamut_clamp(xy: Sequence[float], gamut: Sequence[Sequence[float]]) -> tuple[float, float]:
    """`xy` moved to the nearest point of the bulb's colour gamut triangle (itself when inside).

    Measured on Middle light 8 (LCB002, gamut C), 2026-10-27/28: a PUT xy [0.1391, 0.109] reads
    back verbatim, then 20-50 s later the bridge reports [0.1548, 0.1086] -- the nearest point on
    the blue-green edge, which this computes to 4 decimals."""
    x, y = float(xy[0]), float(xy[1])
    a, b, c = ((float(p[0]), float(p[1])) for p in gamut)

    def side(p: tuple[float, float], q: tuple[float, float], r: tuple[float, float]) -> float:
        return (q[0] - p[0]) * (r[1] - p[1]) - (q[1] - p[1]) * (r[0] - p[0])
    s1, s2, s3 = side(a, b, (x, y)), side(b, c, (x, y)), side(c, a, (x, y))
    if (s1 >= 0 and s2 >= 0 and s3 >= 0) or (s1 <= 0 and s2 <= 0 and s3 <= 0):
        return x, y

    def nearest(p: tuple[float, float], q: tuple[float, float]) -> tuple[float, float]:
        dx, dy = q[0] - p[0], q[1] - p[1]
        t = max(0.0, min(1.0, ((x - p[0]) * dx + (y - p[1]) * dy) / (dx * dx + dy * dy)))
        return p[0] + t * dx, p[1] + t * dy
    return min((nearest(a, b), nearest(b, c), nearest(c, a)), key=lambda q: (q[0] - x) ** 2 + (q[1] - y) ** 2)


def readback_mismatch(node: Mapping[str, Any], body: Mapping[str, Any]) -> list[str]:
    """The written keys whose readback does not equal what was written.
    EVERY key of a structural body is compared, `conditions`/`actions`/`lightstates` included;
    a written key the readback lacks is a mismatch. `lightstates` is a per-light partial update,
    so each written light's written attributes are compared. `transitiontime` is not state."""
    out: list[str] = []
    for k, v in body.items():
        if k == "transitiontime":
            continue
        if k not in node:
            out.append(k)
        elif k == "lightstates" and isinstance(v, Mapping):
            have = node[k] if isinstance(node[k], Mapping) else {}
            for lid, st in v.items():
                g = have.get(lid)
                got: Mapping[str, Any] = g if isinstance(g, Mapping) else {}
                # a lightstate's `transitiontime` is not state: the bridge does not echo it on the
                # scene read (measured on a test bridge, 2026-10-27: PUT {bri, on, xy,
                # transitiontime: 4} read back {bri, on, xy}); comparing it made every edit lost_race
                if not isinstance(st, Mapping) or any(a not in got or not _same(got[a], x) for a, x in st.items()
                                                      if a != "transitiontime"):
                    out.append(f"lightstates.{lid}")
        elif not _same(node[k], v):
            out.append(k)
    return out


def _advance(state: dict[tuple[Class, str], Resource], op: Op) -> None:
    """`state` after `op` (validation's model of the plan): a create adds the plan's own resource
    under its `$ref` id (a rule created earlier in the plan references what a
    later delete would free), a delete removes the resource, a whole-resource modify merges its body."""
    key = (op.addr.cls, op.addr.id)
    if op.kind is OpKind.create:
        state[key] = Resource(op.addr.cls, op.addr.id, dict(op.body or {}))
    elif op.kind is OpKind.delete:
        state.pop(key, None)
    elif op.kind in (OpKind.modify, OpKind.adopt, OpKind.release) and not op.addr.subpath and key in state \
            and op.body is not None:
        # an adopt/release carrying `status` writes it too
        cur = state[key]
        state[key] = Resource(cur.cls, cur.id, {**cur.body, **op.body})


def _ct_range_of(light: Mapping[str, Any]) -> dict[str, Any]:
    """The light's `capabilities.control.ct` {min, max}, kept with a member's pre-image so a
    readback can allow for the bridge clamping ct into the bulb's range."""
    ct = ((light.get("capabilities") or {}).get("control") or {}).get("ct")
    return {"ct_range": dict(ct)} if isinstance(ct, Mapping) else {}


def _gamut_of(light: Mapping[str, Any]) -> dict[str, Any]:
    """The light's `capabilities.control.colorgamut` (three xy corners), when it has a valid one."""
    g = ((light.get("capabilities") or {}).get("control") or {}).get("colorgamut")
    if not (isinstance(g, list) and len(g) == 3 and all(
            isinstance(p, list) and len(p) == 2 and all(isinstance(v, (int, float)) and not isinstance(v, bool)
                                                        for v in p) for p in g)):
        return {}
    return {"gamut": [list(p) for p in g]}


def _same_light_attr(k: str, want: Any, got: Any, gamut: Sequence[Sequence[float]] | None) -> bool:
    """`got` shows `want` for light attribute `k`. For `xy`, the bulb later reports an out-of-gamut
    request as its nearest point in gamut (measured on light 8: [0.1391, 0.109] echoed,
    then [0.1548, 0.1086] 20-50 s later), so `got` may equal either. An in-gamut `want` projects to
    itself: no allowance. Without a gamut, or for any other attribute, plain `_same`."""
    if _same(want, got):
        return True
    if k != "xy" or not gamut or not (isinstance(want, list) and len(want) == 2 and isinstance(got, list)):
        return False
    try:
        return _same(list(gamut_clamp(want, gamut)), got)
    except (TypeError, ValueError, ZeroDivisionError):
        return False


def light_state_mismatch(state: Mapping[str, Any], body: Mapping[str, Any],
                         ct_range: Mapping[str, Any] | None = None,
                         gamut: Sequence[Sequence[float]] | None = None) -> list[str]:
    """The written light attributes the readback does not show, at the bridge's own tolerances:
    on/bri/hue/sat exact, xy within its quantisation (`_XY_TOL`), ct exact
    after clamping to the bulb's range. Measured on a test bridge's light 8 (2026-10-27): bri, ct 153..500
    and xy (even outside gamut C) read back exactly as written, immediately, transition or not.
    An attribute the light does not have (an on/off plug's bri) is not compared; `alert` and
    `transitiontime` are not state. A relative write (`*_inc`) can never be verified by value:
    it is always a mismatch, never skipped (`execute` refuses them anyway)."""
    out: list[str] = [k for k in body if k in _RELATIVE]
    for k, v in body.items():
        if k not in ("on", "bri", "ct", "xy", "hue", "sat") or k not in state:
            continue
        got = state[k]
        if k == "ct" and isinstance(v, int) and ct_range:
            lo, hi = ct_range.get("min"), ct_range.get("max")
            v = max(lo, v) if isinstance(lo, int) else v
            v = min(hi, v) if isinstance(hi, int) else v
        if k in ("on", "bri", "ct", "hue", "sat"):
            if isinstance(v, bool) or isinstance(got, bool):
                bad = got is not v
            else:
                bad = got != v
        else:
            bad = not _same_light_attr(k, v, got, gamut)  # xy: the bulb may report its gamut clamp
        if bad:
            out.append(k)
    return out


def verify(kind: OpKind, addr: Address, body: Mapping[str, Any] | None, readback: Mapping[str, Any] | None, *,
           recalled: Mapping[str, Any] | None = None) -> list[str]:
    """THE readback verification, one function for EVERY op kind: the fields on
    which `readback` (the resource as re-read after the write; None = the bridge says it does not
    exist) does not show what the op asked for. `[]` = verified.

      * create: the resource exists and shows the SUBMITTED body (tag included) on every written
        key; nested objects are compared on the keys written (a sensor's `state` also carries
        `lastupdated`). A competing write between POST and readback is never recorded as ours.
      * modify: `intent_mismatch` (light/group state at the bridge's tolerances, a recall against
        the scene's lightstates, structural keys exactly).
      * delete: the resource is gone.
    """
    match kind:
        case OpKind.create:
            if readback is None:
                return ["<resource>"]
            return _subset_mismatch(readback, body or {})
        case OpKind.modify:
            return intent_mismatch(addr, body or {}, readback, recalled=recalled)
        case OpKind.delete:
            return [] if readback is None else ["<resource>"]
        case OpKind.adopt | OpKind.release:
            # the resource still exists and shows the status the op wrote (no body: existence only)
            return ["<resource>"] if readback is None else readback_mismatch(readback, body or {})
        case _:
            assert_never(kind)


def _subset_mismatch(node: Mapping[str, Any], body: Mapping[str, Any], prefix: str = "") -> list[str]:
    out: list[str] = []
    for k, v in body.items():
        if k == "transitiontime":
            continue
        if k not in node:
            out.append(prefix + k)
        elif isinstance(v, Mapping) and isinstance(node[k], Mapping):
            out += _subset_mismatch(node[k], v, f"{prefix}{k}.")
        elif not _same(node[k], v):
            out.append(prefix + k)
    return out


def intent_mismatch(addr: Address, body: Mapping[str, Any], post: Mapping[str, Any] | None, *,
                    recalled: Mapping[str, Any] | None = None) -> list[str]:
    """The written fields on which the live post-image does not show the intended body.
    A missing resource (post None) shows nothing: every written field mismatches."""
    if post is None:
        return ["<resource>"]
    if addr.cls is Class.lights and addr.subpath == ("state",):
        st = _node(post, ("state",))
        return [f"state.{k}" for k in light_state_mismatch(st, body, _ct_range_of(post).get("ct_range"),
                                                                 _gamut_of(post).get("gamut"))]
    if addr.cls is Class.groups and addr.subpath == ("action",):
        members = post.get("_members") or {}
        if "scene" in body:
            if recalled is None:
                return ["scene"]  # a recall's effect cannot be read off the bridge without the scene
            out = []
            for lid, want in sorted(recalled.items()):
                m = members.get(str(lid))
                if m is None or not isinstance(want, Mapping):
                    continue  # a scene light that is not in this group: the recall does not set it
                out += [f"_members.{lid}.{k}" for k in light_state_mismatch(_node(m, ("state",)), want,
                                                                             m.get("ct_range"), m.get("gamut"))]
            return out
        out = []
        for lid, m in sorted(members.items()):
            out += [f"_members.{lid}.{k}" for k in light_state_mismatch(_node(m, ("state",)), body, m.get("ct_range"),
                                                                       m.get("gamut"))]
        return out
    if addr.cls is Class.lights and addr.subpath == ("config",):
        # device_config `startup`: the bridge reports the whole object; only the sub-keys written are compared
        return _subset_mismatch(_node(post, addr.subpath), body)
    return readback_mismatch(_node(post, addr.subpath), body)


def _changed(addr: Address, body: Mapping[str, Any], pre: Mapping[str, Any] | None,
             post: Mapping[str, Any] | None) -> bool:
    """Did any attribute a rejected modify asked for change between pre- and post-image?
    Used only to tell "nothing happened" (no op) from "something we cannot attribute happened"
    (`unknown`); a change is never claimed as ours from this."""
    pre, post = pre or {}, post or {}
    if addr.cls is Class.groups and addr.subpath == ("action",):
        keys = _STATE_FIELDS if "scene" in body else tuple(k for k in body if k in _STATE_FIELDS)
        pm, qm = pre.get("_members") or {}, post.get("_members") or {}
        return any(_node(pm.get(lid), ("state",)).get(k) != _node(qm.get(lid), ("state",)).get(k)
                   for lid in set(pm) | set(qm) for k in keys)
    a, b = _node(pre, addr.subpath), _node(post, addr.subpath)
    return any(a.get(k) != b.get(k) for k in body if k != "transitiontime")


def _scene_lightstate(s: Any) -> dict[str, Any]:
    if not isinstance(s, Mapping):
        return {}
    return {k: s[k] for k in ("on", "bri", "ct", "xy", "hue", "sat") if k in s}

