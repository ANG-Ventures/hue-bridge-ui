"""`ProgramControl`: the seam `web/` uses for the switch / motion programmer.

    view(bridge)                  -> BridgeView      fresh writer read (writable bridge) or the cache
    compile(source, view)         -> CompiledPlan    pure (HueV1RulesBackend.compile)
    install(bridge, source, digest, principal, ack_conflicts) -> Receipt   re-compiles on a fresh read; refuses
                                                  on a plan that differs from the one previewed (digest), or
                                                  when the live foreign-conflict set is not the acked one
    conflicts(source, view)       -> [rule id]       enabled non-ours rules on an input the source binds
    uninstall(bridge, receipt_id, principal)   -> Receipt   HueV1RulesBackend.uninstall
    installed(bridge)             -> [Receipt]       our programs still installed on that bridge
    receipt(bridge, receipt_id)   -> Receipt | None

The install gate: `install_enabled=False` makes
`install()` refuse with `install_gated` before any read or write. The runtime constructs it from the
code constant `INSTALL_GATE_OPEN`, so opening it takes a reviewed commit, never an env flip.
"""

from __future__ import annotations

import hashlib
import json
import threading
from collections.abc import Callable, Collection, Mapping
from typing import TYPE_CHECKING, Any, Protocol

from hue_bridge_ui.backend import BridgeView, CompiledPlan, ReceiptSnapshot
from hue_bridge_ui.core.address import Class, Resource
from hue_bridge_ui.core.ownership import Ownership, classify
from hue_bridge_ui.core.receipts import Receipt, is_sequence_receipt
from hue_bridge_ui.core.refs import RefsError, refs
from hue_bridge_ui.model.automation import Automation, Button, Dark, Daylight, ModelError, Presence, Rotary, from_json
from hue_bridge_ui.web.programs import conflicts as _input_conflicts
from hue_bridge_ui.writer.errors import Code, WriteRefused
from hue_bridge_ui.config import owner

if TYPE_CHECKING:
    from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend

__all__ = ["INSTALL_GATE_OPEN", "ProgramControl", "plan_digest"]

# The programmer shipped with the install control OFF. Opened in a reviewed commit
# once its hardening and the single-owner live test rig merged. Install stays bound
# by HUE_BRIDGE_UI_WRITABLE_BRIDGES, the permit, ID_POISONED, receipts; uninstall is the receipt revert.
INSTALL_GATE_OPEN = True
_CLASSES = ("lights", "groups", "scenes", "rules", "schedules", "sensors", "resourcelinks")


class _Cache(Protocol):
    def items(self, bridge_id: str, cls: str) -> list[tuple[str, dict[str, Any]]]: ...

    def bridge_meta(self, bridge_id: str) -> Mapping[str, Any]: ...

    def our_key_tokens(self, bridge_id: str) -> frozenset[str]: ...


# identity fields of a referenced resource (never volatile state): a delete + re-create under the same
# id, a re-pointed scene/group or a change of owner all change one of these
_IDENTITY = ("name", "type", "modelid", "uniqueid", "owner", "lights", "group", "recycle", "class")
# a scene is also WHAT it sets: its lightstates when the read carries them (single-scene GET), and always its
# `lastupdated`, which the bridge bumps on every lightstate store (`/api/full` omits lightstates). A scene
# re-stored since the preview changes the digest
_SCENE_IDENTITY = ("lightstates", "lastupdated", "version")


def _ident(cls: str, body: Mapping[str, Any]) -> dict[str, Any]:
    keys = _IDENTITY + (_SCENE_IDENTITY if cls == Class.scenes.value else ())
    return {k: body.get(k) for k in keys if k in body}


def _identities(plan: CompiledPlan, view: BridgeView) -> list[list[Any]]:
    out: dict[tuple[str, str], list[Any]] = {}
    for o in plan.ops:
        try:
            rs = refs(Resource(o.addr.cls, o.addr.id, o.body))
        except RefsError:
            continue  # the compiler already validated every op; an unreadable shape adds nothing
        for ref in rs:
            if ref.addr.is_ref:
                continue
            key = (ref.addr.cls.value, ref.addr.id)
            if key in out:
                continue
            live = view.get(ref.addr.resource)
            body = live.body if live is not None else None
            out[key] = [*key, None if body is None else _ident(key[0], body)]
            # a group / scene acts through its member lights: a light replaced under the same id (new
            # uniqueid) behind an unchanged membership list changes the digest too
            members = body.get("lights") if body is not None else None
            for lid in members if isinstance(members, list) else []:
                lk = (Class.lights.value, str(lid))
                if lk not in out:
                    lb = view.resources.get((Class.lights, str(lid)))
                    out[lk] = [*lk, None if lb is None else {k: lb.body.get(k) for k in _IDENTITY if k in lb.body}]
    return [out[k] for k in sorted(out)]


Binding = tuple[Any, ...]


def _bindings(source: Automation) -> frozenset[Binding]:
    """The device events a program reacts to: (kind, sensor, event...). Internal triggers (group power, memory
    sensors) are not bindings; two programs may both watch a room go off."""
    out: set[Binding] = set()
    for p in source.programs:
        t = p.trigger
        if isinstance(t, Button):
            out.add(("button", t.sensor, t.button, t.gesture.value))
        elif isinstance(t, Rotary):
            out.add(("rotary", t.sensor, t.clockwise))
        elif isinstance(t, Presence):
            out.add(("presence", t.sensor, t.present, t.after_s))
        elif isinstance(t, Dark):
            out.add(("dark", t.sensor, t.dark, t.after_s))
        elif isinstance(t, Daylight):
            out.add(("daylight", t.sensor, t.daylight, t.after_s))
    return frozenset(out)


def _bindings_of(r: Receipt) -> frozenset[Binding]:
    """An installed program's bindings, read back from the source its receipt recorded."""
    try:
        return _bindings(from_json(r.source_snapshot.get("automation")))
    except (ModelError, TypeError, ValueError):
        return frozenset()


def _binding_words(b: Binding) -> str:
    kind, sensor = b[0], b[1]
    if kind == "button":
        return f"sensor {sensor} button {b[2]} ({b[3]})"
    if kind == "rotary":
        return f"sensor {sensor} ring {'clockwise' if b[2] else 'anticlockwise'}"
    return f"sensor {sensor} {kind} {b[2]}" + (f" after {b[3]} s" if b[3] else "")


def plan_digest(plan: CompiledPlan, view: BridgeView) -> str:
    """What the preview showed, as a hash: every op (class, symbol, body) in order, plus the identity of
    every existing resource those ops reference. Install refuses when the plan
    compiled at install time hashes differently: the ops changed, or a group / scene / sensor they
    point at was replaced, re-pointed or re-owned since the preview."""
    ops = [[o.kind.value, o.addr.cls.value, o.addr.id, o.body] for o in plan.ops]
    return hashlib.sha256(json.dumps([plan.bridge_id, plan.automation_id, ops, _identities(plan, view)],
                                     sort_keys=True, default=str).encode()).hexdigest()[:16]


class ProgramControl:
    def __init__(self, cache: _Cache, *, compile_fn: Callable[[Automation, BridgeView], CompiledPlan],
                 backend: HueV1RulesBackend | None = None, install_enabled: bool = False,
                 writable: frozenset[str] = frozenset()) -> None:
        self._cache = cache
        self._compile = compile_fn
        self._backend = backend
        self.install_enabled = install_enabled
        self._writable = frozenset(b.upper() for b in writable)
        self._lock = threading.Lock()

    def writable(self) -> frozenset[str]:
        return self._writable

    # ------------------------------------------------------------------ reads
    def view(self, bridge_id: str) -> BridgeView:
        """A writable bridge: the backend's fresh read (what install will compile against). Any other
        bridge: the cache (the 30 s poll), receipts unknown, for a read-only preview."""
        bid = bridge_id.upper()
        if self._backend is not None and bid in self._writable:
            return self._backend.view(bid)
        res = {(Class(c), str(i)): Resource(Class(c), str(i), b) for c in _CLASSES
               for i, b in self._cache.items(bid, c)}
        caps = self._cache.bridge_meta(bid).get("capabilities")
        return BridgeView(bid, res, caps if isinstance(caps, Mapping) else {}, self._cache.our_key_tokens(bid),
                          ReceiptSnapshot(), "")

    def compile(self, source: Automation, view: BridgeView) -> CompiledPlan:
        return self._compile(source, view)

    def conflicts(self, source: Automation, view: BridgeView) -> list[str]:
        """the enabled rules NOT ours (verdict on `view`) on any physical input `source` binds. A
        tagged rule with no receipt (`recovered_claim`) is not ours, so it counts."""
        ctx = view.ctx()
        foreign = [(r.id, r.body) for (cls, _), r in sorted(view.resources.items(), key=lambda kv: kv[0][1])
                   if cls is Class.rules and classify(r, ctx).ownership in (Ownership.foreign, Ownership.shared_unowned,
                                                                              Ownership.recovered_claim)]
        return _input_conflicts(foreign, source)

    def installed(self, bridge_id: str, view: BridgeView | None = None) -> list[Receipt]:
        """`view`: the page's one read of this bridge, passed down (else `inspect` reads it)."""
        if self._backend is None or bridge_id.upper() not in self._writable:
            return []
        return [r for r in self._backend.inspect(bridge_id.upper(), view) if isinstance(r, Receipt)]

    def receipt(self, bridge_id: str, receipt_id: str) -> Receipt | None:
        if self._backend is None or bridge_id.upper() not in self._writable:
            return None
        w = self._backend.writers.get(bridge_id.upper())
        r = w.store.get(receipt_id) if w is not None else None
        return r if isinstance(r, Receipt) and r.bridge_id == bridge_id.upper() else None

    # ------------------------------------------------------------------ writes
    def install(self, bridge_id: str, source: Automation, digest: str, principal: str,
                ack_conflicts: Collection[str] = ()) -> Receipt:
        """`ack_conflicts`: the ids of the foreign rules the plan showed as "both will run". Install
        recomputes the set on its fresh read; a non-empty set that is not exactly the acked one refuses."""
        bid = bridge_id.upper()
        if not self.install_enabled:
            raise WriteRefused(Code.OWNERSHIP, "install_gated",
                               "programmer installs are switched off until the 3a hardening lands")
        if principal != owner():
            raise WriteRefused(Code.OWNERSHIP, "principal", f"{principal} may read and revert, not install")
        if self._backend is None or bid not in self._writable:
            raise WriteRefused(Code.OWNERSHIP, "bridge_not_writable", bid)
        with self._lock:
            mine = _bindings(source)
            for r in self.installed(bid):
                if r.automation_id == f"auto:{source.id}":
                    # one program per device: a second install (double click, two tabs) would duplicate every
                    # rule; uninstall first (server side of the client's single flight)
                    raise WriteRefused(Code.DIVERGED, "already_installed",
                                       "this program is already installed; uninstall it first")
                # the generic editor can save the same button under another id: compare what is BOUND, not
                # the id. Two programs on one event would both fire on every press.
                taken = sorted(mine & _bindings_of(r))
                if taken:
                    raise WriteRefused(Code.DIVERGED, "trigger_bound",
                                       f"{_binding_words(taken[0])} is already bound by installed program "
                                       f"{r.receipt_id}; uninstall that first")
            view = self._backend.view(bid)
            plan = self._backend.compile(source, view)
            if plan_digest(plan, view) != digest:
                raise WriteRefused(Code.DIVERGED, "plan_changed",
                                   "the bridge changed since the preview; preview again")
            live = self.conflicts(source, view)
            if live and set(live) != {str(x) for x in ack_conflicts}:
                # bound to the ids the plan showed: a new, gone or swapped foreign rule refuses
                raise WriteRefused(Code.DEPENDENCY, "foreign_conflict", ",".join(live))
            return self._backend.install(plan)

    def uninstall(self, bridge_id: str, receipt_id: str, principal: str) -> Receipt:
        bid = bridge_id.upper()
        if self._backend is None or bid not in self._writable:
            raise WriteRefused(Code.OWNERSHIP, "bridge_not_writable", bid)
        r = self.receipt(bid, receipt_id)
        if r is None or not r.automation_id.startswith("auto:"):
            raise WriteRefused(Code.MISSING, "no_such_program", receipt_id)
        if is_sequence_receipt(r):
            raise WriteRefused(Code.OWNERSHIP, "sequence_requires_effects",
                               "stop and uninstall sequences through Effects")
        with self._lock:  # the revert receipt records the calling principal
            prev = self._backend.principal
            self._backend.principal = principal
            try:
                return self._backend.uninstall(r)
            finally:
                self._backend.principal = prev
