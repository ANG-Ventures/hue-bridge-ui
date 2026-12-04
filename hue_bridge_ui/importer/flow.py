"""The import lifecycle on a bridge: every write goes through `BridgeWriter`.

    proposal = propose_import(be, bridge, bundle)            read + decompile + diff; journals record `diffed`
    receipt  = start_trial(be, bridge, import_id)            ONE plan: adopt every cluster resource, disable the
                                                             originally enabled rules, install ours  -> `trial`
    restore(be, bridge, import_id, force=False)              revert that plan: ours deleted, originals re-enabled
                                                             exactly as recorded, adoptions released -> `restored`
    keep(be, bridge, import_id)                              only after ours fired             -> `kept`
    retire_rows(be, bridge, import_id)                       the `retired_adopted` rows for the 4C door (one-way);
                                                             refused unless `kept`
    check_imports(be, bridge)                                poll: `adopted_drift`, `switch_unbound` (LOUD)

Originals are never deleted here: Retire is the foreign-delete door's, never this module's.
"""

from __future__ import annotations

import os
import secrets
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import wraps
from typing import Any, Concatenate, ParamSpec, TypeVar

from hue_bridge_ui.backend import BridgeView
from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.core.address import Address, Class, Resource, canonical, parse
from hue_bridge_ui.core.adopt import adopt_fingerprint
from hue_bridge_ui.core.cleanup import Predicate
from hue_bridge_ui.core.ownership import Ownership, classify
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, Receipt, ReceiptOp, landed_create
from hue_bridge_ui.core.tag import creating_op
from hue_bridge_ui.core.refs import RefsError, refs
from hue_bridge_ui.importer.cluster import ImportCapacity, Proposal, clusters, owner_labels_from_env, propose
from hue_bridge_ui.importer.decompile import ImportUnsupported
from hue_bridge_ui.writer.errors import Code, WriteRefused
from hue_bridge_ui.config import owner
from hue_bridge_ui.writer.writer import BridgeWriter, Op, Plan, reserve_exceptions

__all__ = ["RetireRow", "check_imports", "import_view", "keep", "kept_addresses", "propose_import", "restore",
           "retire_rows", "settle_retired", "start_trial"]

AlertHook = Callable[[str, str, str], None]
_DEFAULT_RESERVE = 5
_P = ParamSpec("_P")
_T = TypeVar("_T")


def _serialized(fn: Callable[Concatenate[HueV1RulesBackend, str, _P], _T]) \
        -> Callable[Concatenate[HueV1RulesBackend, str, _P], _T]:
    """The lifecycle state check, bridge effects and state commit share the writer's reentrant lock."""
    @wraps(fn)
    def run(be: HueV1RulesBackend, bridge: str, /, *args: _P.args, **kwargs: _P.kwargs) -> _T:
        with be.writer(bridge.upper()).lock:
            return fn(be, bridge, *args, **kwargs)
    return run


@dataclass(frozen=True, slots=True)
class RetireRow:
    """One row the 4C door's dry run takes for an import's Retire (predicate `retired_adopted`)."""

    bridge_id: str
    address: Address
    predicate: Predicate


def import_view(be: HueV1RulesBackend, bridge: str) -> BridgeView:
    """The backend's compile view plus `config` (its whitelist names the owner labels the importer checks)."""
    v = be.view(bridge)
    from hue_bridge_ui.core.address import Resource
    from hue_bridge_ui.writer.writer import bridge_read
    cfg = bridge_read(be.writer(bridge).reader.full).get("config") or {}
    return BridgeView(v.bridge_id, {**v.resources, (Class.config, ""): Resource(Class.config, "", dict(cfg))},
                      v.capabilities, v.our_key_tokens, v.receipts, v.localtime, sched_token=v.sched_token,
                      adoptions=v.adoptions, utc=v.utc)


def _reserve_exceptions(env: Mapping[str, str] | None) -> Mapping[str, tuple[str, int]]:
    try:
        return reserve_exceptions(os.environ if env is None else env)
    except ValueError as e:
        raise WriteRefused(Code.CAPACITY, "reserve_exception_malformed", str(e)) from None


def _record(be: HueV1RulesBackend, bridge: str, import_id: str) -> tuple[str, dict[str, Any]]:
    rec = be.writer(bridge).store.import_record(import_id)
    if rec is None or rec[0] != bridge.upper():
        raise WriteRefused(Code.MISSING, "no_such_import", import_id)
    return rec[1], rec[2]


@_serialized
def propose_import(be: HueV1RulesBackend, bridge: str, bundle: str, *, env: Mapping[str, str] | None = None,
                   reserve_exception: bool = False) -> tuple[str, Proposal]:
    """Steps 1-4 on a fresh read, then journal the record `diffed`. `reserve_exception` asks for the
    lowered rule reserve on a bridge `HUE_BRIDGE_UI_RESERVE_EXCEPTION` names; anywhere else it refuses."""
    bid = bridge.upper()
    exceptions = _reserve_exceptions(env) if reserve_exception else {}
    if reserve_exception and bid not in exceptions:
        raise WriteRefused(Code.CAPACITY, "reserve_exception_bridge", bid)
    reserve = exceptions[bid][1] if reserve_exception else _DEFAULT_RESERVE
    view = import_view(be, bid)
    hit = [c for c in clusters(view) if c.bundle == bundle]
    if not hit:
        raise ImportUnsupported("not_a_cluster", f"/resourcelinks/{bundle}")
    p = propose(view, hit[0], owner_labels_from_env(os.environ if env is None else env), reserve=reserve)
    if not p.diffed:
        raise ImportUnsupported("divergent", f"{len(p.diff.divergent)} divergent trace(s); edit the source")
    iid = "im_" + secrets.token_hex(6)
    be.writer(bid).record_import(iid, "diffed", {**p.record(), "reserve_exception": reserve_exception})
    return iid, p


@_serialized
def start_trial(be: HueV1RulesBackend, bridge: str, import_id: str, *, env: Mapping[str, str] | None = None,
                principal: str | None = None) -> Receipt:
    """Step 5: ONE writer plan (one WAL): adopt every cluster resource (the originally enabled rules adopted
    WITH `status: disabled`), then install ours. Re-proposes on a fresh read first: the fingerprints and the
    compiled plan must be the record's (anything changed since the diff refuses)."""
    bid = bridge.upper()
    own = owner()
    principal = own if principal is None else principal
    if principal != own or be.principal != own:
        # adopt is the owner's; the install runs as the backend's principal, so both must be the owner
        raise WriteRefused(Code.OWNERSHIP, "adopt_principal", principal if principal != own else be.principal)
    state, rec = _record(be, bid, import_id)
    if state == "diffed" and _plans_of(be, bid, import_id):
        raise WriteRefused(Code.SHAPE, "import_plan_already_started", import_id)
    if state != "diffed":
        raise WriteRefused(Code.SHAPE, "import_not_diffed", f"{import_id}: {state}")
    view = import_view(be, bid)
    hit = [c for c in clusters(view) if c.bundle == rec.get("bundle")]
    if not hit:
        raise WriteRefused(Code.MISSING, "cluster_gone", str(rec.get("bundle")))
    exceptions = _reserve_exceptions(env) if rec.get("reserve_exception") else {}
    reserve = exceptions[bid][1] if bid in exceptions else _DEFAULT_RESERVE
    try:
        p = propose(view, hit[0], owner_labels_from_env(os.environ if env is None else env), reserve=reserve,
                    run_diff=False)
    except ImportCapacity as e:
        raise WriteRefused(Code.CAPACITY, "under_reserve", str(e)) from None
    if p.digest() != rec.get("digest"):
        raise WriteRefused(Code.DIVERGED, "import_changed_since_diff", import_id)
    enabled = set(rec.get("enabled") or [])
    prefix: list[Op] = []
    for key in rec.get("cluster") or []:
        a = parse(key)
        body = {"status": "disabled"} if a.cls is Class.rules and a.id in enabled else None
        expected = ("enabled" if a.id in enabled else "disabled") if a.cls is Class.rules else None
        prefix.append(Op(OpKind.adopt, a, body, expect_tag=None, import_id=import_id, expect_status=expected))
    w = be.writer(bid)
    try:
        r = be.install(p.plan, prefix=tuple(prefix), snapshot={"import_id": import_id})
    except Exception:
        # the install removed whatever of ours landed; the adoptions of THIS import are released here, and only
        # for a plan whose cleanup finished: a replacement still on the bridge keeps its originals disabled
        # (else both automations run). An unfinished cleanup is retried by `reap_partial`, then Restore releases.
        for rid_ in _plans_of(be, bid, import_id):
            r_ = w.store.get(rid_)
            if r_ is not None and r_.source_snapshot.get("cleanup_pending") is not False:
                w._alert("import_release_held", bid,
                         f"{import_id} {rid_}: replacement cleanup unfinished; originals stay disabled")
                continue
            _release_failed(be, bid, rid_, principal)
        raise
    w.record_import(import_id, "trial", {"receipt_id": r.receipt_id, "trial_started": view.localtime})
    return r


def _plans_of(be: HueV1RulesBackend, bid: str, import_id: str) -> list[str]:
    """The receipts of THIS import's step-5 plans (a failed or crash-recovered one included): named by the source
    snapshot OR by an adoption leg bound to this import (the writer binds through Op.import_id)."""
    w = be.writer(bid)
    out = []
    for rid, b, _ in w.store.all_rows():
        r = w.store.get(rid) if b == bid else None
        if r is not None and (r.source_snapshot.get("import_id") == import_id or any(
                o.kind is OpKind.adopt and o.adopt is not None and o.adopt.import_id == import_id for o in r.ops)):
            out.append(rid)
    return out


def _bindings_of(w: BridgeWriter, bid: str, import_id: str) -> list[str]:
    """The live bindings THIS import still holds (canonical addresses)."""
    return [f"/{cls}/{id_}" for b, cls, id_, _ in w.store.adopted_rows()
            if b == bid and _held_by(w.store.adoption(bid, Class(cls), id_), import_id)]


def _restored(w: BridgeWriter, bid: str, import_id: str, out: Receipt | None) -> None:
    """Record `restored` only once no binding of the import remains."""
    left = _bindings_of(w, bid, import_id)
    if left:
        raise WriteRefused(Code.DIVERGED, "restore_bindings_remain", f"{import_id}: {left}")
    w.record_import(import_id, "restored", {"restore_receipt": None if out is None else out.receipt_id})


def _held_by(held: ReceiptOp | None, import_id: str) -> bool:
    """The live binding exists and is THIS import's (another import may hold the same address now)."""
    return held is not None and held.adopt is not None and held.adopt.import_id == import_id


def _release_failed(be: HueV1RulesBackend, bid: str, receipt_id: str, principal: str) -> Receipt | None:
    """A failed step 5 (the install already removed its creates): re-enable and release every adoption that
    plan made and still holds, so no switch is left with its originals disabled and nothing of ours."""
    w = be.writer(bid)
    done: Receipt | None = None
    for rid in (receipt_id,):
        r = w.store.get(rid)
        if r is None or not any(o.kind is OpKind.adopt and o.outcome is OpOutcome.ok for o in r.ops):
            continue
        live = [o for o in r.ops if o.kind is OpKind.adopt and o.adopt is not None
                and _held_by(w.store.adoption(bid, o.addr.cls, o.addr.id), o.adopt.import_id)]
        ops = []
        for o in reversed(live):
            assert o.adopt is not None
            was = (o.pre_image or {}).get("status")
            held = w.store.adoption(bid, o.addr.cls, o.addr.id)  # the projected status
            body = {"status": was} if o.addr.cls is Class.rules and isinstance(was, str) and held is not None and \
                held.adopt is not None and was != held.adopt.written_status else None
            ops.append(Op(OpKind.release, o.addr.resource, body, expect_tag=None, import_id=o.adopt.import_id))
        if ops:
            done = w.execute(Plan(bid, f"release:{rid}", tuple(ops), {"releases": rid}), principal=principal)
    return done


@_serialized
def restore(be: HueV1RulesBackend, bridge: str, import_id: str, *, force: bool = False,
            principal: str | None = None) -> Receipt | None:
    """Restore = revert the trial plan: ours deleted, the recorded rules re-enabled, every adoption released.
    The pre-flight compares each adopted resource's whole pre-image (volatile base) and `status` against what
    the adopt wrote; any drift refuses all. `force` (typed) restores `status` only."""
    bid = bridge.upper()
    principal = owner() if principal is None else principal
    state, rec = _record(be, bid, import_id)
    w = be.writer(bid)
    open_ = w.unsettled_import_plans(import_id)
    if open_:
        # a status write whose readback was lost: the plan has no receipt yet, so nothing here can release it.
        # The record stays as it is until the reconciler settles the plan
        raise WriteRefused(Code.DIVERGED, "restore_unsettled",
                           f"{import_id}: plan(s) {open_} unsettled; reopen the writer to reconcile, then Restore")
    if state == "diffed":
        # step 5 never closed `trial` (a crash). A plan the reconciler closed as `recovered` had its creates
        # removed by reap_partial: release what it adopted. A plan that closed COMPLETE (the crash fell between
        # its write_log and the `trial` record) is reverted whole, exactly as a trial's Restore.
        out: Receipt | None = None
        for rid_ in _plans_of(be, bid, import_id):
            r_ = w.store.get(rid_)
            if r_ is not None and not r_.source_snapshot.get("recovered") \
                    and "cleanup_pending" not in r_.source_snapshot:
                out = w.revert(rid_, principal=principal, force=force, confirm=f"force {rid_}" if force else None)
            else:
                if r_ is not None and r_.source_snapshot.get("cleanup_pending") is not False:
                    be.reap_partial(bid)  # our creates of that plan go first, rules first
                    r_ = w.store.get(rid_)
                    if r_ is None or r_.source_snapshot.get("cleanup_pending") is not False:
                        raise WriteRefused(Code.DIVERGED, "restore_cleanup_unfinished",
                                           f"{rid_}: our creates are not all gone; originals stay disabled")
                out = _release_failed(be, bid, rid_, principal) or out
        _restored(w, bid, import_id, out)
        return out
    if state != "trial":
        raise WriteRefused(Code.SHAPE, "import_not_in_trial", f"{import_id}: {state}")
    rid = str(rec.get("receipt_id"))
    r = w.store.get(rid)
    if r is None:
        raise WriteRefused(Code.MISSING, "no_such_receipt", rid)
    out = w.revert(rid, principal=principal, force=force, confirm=f"force {rid}" if force else None)
    _restored(w, bid, import_id, out)
    return out


def _ours_fired(view: BridgeView, r: Receipt) -> int:
    n = 0
    for o in r.ops:
        if landed_create(o) and o.addr.cls is Class.rules:
            live = view.get(o.addr.resource)
            if live is None or creating_op(live, r) is not o:  # an id the bridge reused is not ours
                continue
            t = live.body.get("timestriggered")
            n += t if isinstance(t, int) and not isinstance(t, bool) else 0
    return n


@_serialized
def keep(be: HueV1RulesBackend, bridge: str, import_id: str) -> None:
    """Keep is allowed only while the trial is open and after ours fired (a used trial)."""
    bid = bridge.upper()
    state, rec = _record(be, bid, import_id)
    if state != "trial":
        raise WriteRefused(Code.SHAPE, "import_not_in_trial", f"{import_id}: {state}")
    r = be.writer(bid).store.get(str(rec.get("receipt_id")))
    if r is None:
        raise WriteRefused(Code.MISSING, "no_such_receipt", str(rec.get("receipt_id")))
    fired = _ours_fired(be.view(bid), r)
    if fired <= 0:
        raise WriteRefused(Code.SHAPE, "keep_before_ours_fired", f"{import_id}: timestriggered 0")
    be.writer(bid).record_import(import_id, "kept", {"kept_after_fires": fired})


@_serialized
def retire_rows(be: HueV1RulesBackend, bridge: str, import_id: str) -> list[RetireRow]:
    """Step 7's list for the foreign-delete door (one-way): the adopted rules, the adopted CLIP sensors no
    surviving resource names, and the iConnectHue bundle; never a scene. Refused unless the record is `kept`."""
    bid = bridge.upper()
    state, rec = _record(be, bid, import_id)
    if state != "kept":
        raise WriteRefused(Code.SHAPE, "retire_needs_kept", f"{import_id}: {state}")
    view = be.view(bid)
    ctx = view.ctx()
    w = be.writer(bid)
    cluster = [parse(k) for k in rec.get("cluster") or []]
    # adopted AND bound to THIS import: an address released and re-adopted by another import is that one's
    # a sensor candidate is CLIP memory only: a physical switch/presence is never retired
    cand = [a for a in cluster if a.cls is not Class.scenes and (live := view.get(a)) is not None
            and (a.cls is not Class.sensors or str(live.body.get("type", "")).startswith("CLIP"))
            and classify(live, ctx).ownership is Ownership.adopted
            and _held_by(w.store.adoption(bid, a.cls, a.id), import_id)]
    leaving: set[tuple[Class, str]] = {(a.cls, a.id) for a in cand if a.cls is not Class.sensors}
    out = [RetireRow(bid, a, Predicate.retired_adopted) for a in cand
           if a.cls is not Class.sensors or not _named_by_survivor(view, a, leaving)]
    return out


def kept_addresses(be: HueV1RulesBackend) -> Callable[[str], frozenset[Address]]:
    """The 4C door's `kept` hook (`Door(..., kept=)`): per bridge, every Retire row of every `kept` import
    record (the addresses `retired_adopted` may hold for)."""
    def kept(bridge: str) -> frozenset[Address]:
        bid = bridge.upper()
        out: set[Address] = set()
        for iid, b, state in be.writer(bid).store.imports():
            if b == bid and state == "kept":
                out |= {r.address for r in retire_rows(be, bid, iid)}
        return frozenset(out)
    return kept


def _named_by_survivor(view: BridgeView, a: Address, leaving: set[tuple[Class, str]]) -> bool:
    for (cls, rid), res in view.resources.items():
        if (cls, rid) in leaving:
            continue
        try:
            if any(x.addr.resource == a for x in refs(res)):
                return True
        except RefsError:
            return True  # fail closed: an unreadable referrer keeps the sensor
    return False


def _retire_deleted(w: BridgeWriter, bid: str, import_id: str) -> set[Address]:
    """The resources a successful foreign-delete receipt deleted while bound to THIS import, the deleted
    pre-image being the adopted one (identity-bound: a reused id or a drifted body is not proof)."""
    from hue_bridge_ui.writer.journal import receipt_from_json
    held: dict[Address, ReceiptOp] = {}
    deleted: set[Address] = set()
    # WAL order, not current projection plus arbitrary historical receipts: a new adoption/release
    # invalidates every previous delete proof at the same address, even with an identical fingerprint.
    for record in w.journal.records():
        if record.kind.value != "write_log":
            continue
        receipt = receipt_from_json(record.payload["receipt"])
        if receipt.bridge_id != bid:
            continue
        for op in receipt.ops:
            a = op.addr.resource
            if op.kind in (OpKind.adopt, OpKind.release) and op.outcome is OpOutcome.ok:
                deleted.discard(a)
                if op.kind is OpKind.adopt:
                    held[a] = op
                else:
                    held.pop(a, None)
            elif receipt.source_snapshot.get("foreign_delete") and op.kind is OpKind.delete \
                    and op.outcome is OpOutcome.ok and (binding := held.get(a)) is not None \
                    and binding.adopt is not None and binding.adopt.import_id == import_id \
                    and op.pre_image is not None and binding.post_image is not None \
                    and adopt_fingerprint(Resource(a.cls, a.id, op.pre_image)) == \
                    adopt_fingerprint(Resource(a.cls, a.id, binding.post_image)):
                deleted.add(a)
    return deleted


@_serialized
def settle_retired(be: HueV1RulesBackend, bridge: str, import_id: str) -> bool:
    """Step 7's accounting: a `kept` record whose Retire rows are ALL gone from a fresh read (the 4C door
    deleted them) is journaled `retired`. Anything still live keeps it `kept`. Writes nothing to the bridge."""
    bid = bridge.upper()
    state, rec = _record(be, bid, import_id)
    if state != "kept":
        return state == "retired"
    w = be.writer(bid)
    view = be.view(bid)
    # A drifted/reused id disappearing from retire_rows is NOT a completed retirement.
    # Require positive, receipted foreign-delete outcomes for the mandatory original rows.
    deleted = _retire_deleted(w, bid, import_id)
    mandatory = {a for key in rec.get("cluster") or [] if (a := parse(key)).cls in
                 (Class.rules, Class.resourcelinks)}
    if not mandatory or not mandatory <= deleted or any(view.get(a) is not None for a in mandatory):
        return False
    if retire_rows(be, bid, import_id):
        return False
    # A drifted/reused CLIP sensor is excluded from eligible rows, not successfully retired.
    # Only a receipt-proven absent sensor or a live sensor deliberately retained by a survivor may remain.
    for key in rec.get("cluster") or []:
        a = parse(key)
        if a.cls is not Class.sensors:
            continue
        held = w.store.adoption(bid, a.cls, a.id)
        if held is None or (held.post_image or {}).get("type", "").startswith("ZLL"):
            continue
        if view.get(a) is None and a in deleted:
            continue
        if view.get(a) is not None and _named_by_survivor(view, a, set()):
            continue
        return False
    w.record_import(import_id, "retired", {"retired_at": view.localtime})
    return True


@_serialized
def check_imports(be: HueV1RulesBackend, bridge: str, alert: AlertHook) -> list[tuple[str, str]]:
    """The poll's import checks (LOUD): `adopted_drift` for every adopted resource whose legs fail (a
    foreign re-enable is drift), `switch_unbound` for a switch with adopted-disabled originals and no enabled
    rule of ours bound to its button events. A `kept` record whose Retire rows are gone is settled
    `retired` first; a resource that import's Retire deleted is history, never drift."""
    bid = bridge.upper()
    w = be.writer(bid)
    for iid, b, st in w.store.imports():
        if b == bid and st == "kept":
            settle_retired(be, bid, iid)
    # a partial retirement leaves the import `kept`: its receipt-proven deletes are history too
    proven = {iid: _retire_deleted(w, bid, iid) for iid, b, st in w.store.imports()
              if b == bid and st in ("kept", "retired")}
    view = be.view(bid)
    ctx = view.ctx()
    found: list[tuple[str, str]] = []
    adopted_switches: dict[str, str] = {}
    for b, cls, id_, rid in w.store.adopted_rows():
        if b != bid:
            continue
        a = Address(Class(cls), id_)
        held = w.store.adoption(bid, a.cls, a.id)
        live = view.get(a)
        if live is None and held is not None and held.adopt is not None \
                and a in proven.get(held.adopt.import_id, set()):
            continue  # deleted by that import's Retire (receipt-proven): history, not drift
        v = classify(live, ctx) if live is not None else None
        if v is None or v.ownership is not Ownership.adopted:
            detail = f"{canonical(a)}: {'gone' if v is None else v.reason}"
            alert("adopted_drift", bid, detail)
            found.append(("adopted_drift", detail))
        if live is not None and a.cls is Class.rules and live.body.get("status") == "disabled":
            op = w.store.adoption(bid, a.cls, a.id)
            # only an original the adopt itself disabled (enabled before): one already disabled binds nothing
            if op is not None and op.adopt is not None and op.adopt.written_status == "disabled" \
                    and (op.pre_image or {}).get("status") == "enabled":
                for s in _switches_of(live.body):
                    adopted_switches.setdefault(s, rid)
    bound: set[str] = set()
    for (cls, rid), res in view.resources.items():
        if cls is Class.rules and res.body.get("status") == "enabled" and \
                classify(res, ctx).ownership is Ownership.ours:
            bound |= set(_switches_of(res.body))
    for s in sorted(set(adopted_switches) - bound):
        detail = f"/sensors/{s}: originals disabled by {adopted_switches[s]}, no enabled rule of ours bound"
        alert("switch_unbound", bid, detail)
        found.append(("switch_unbound", detail))
    return found


def _switches_of(body: Mapping[str, Any]) -> list[str]:
    out = []
    for c in body.get("conditions") or []:
        p = str(c.get("address", "")).strip("/").split("/")
        if len(p) == 4 and p[0] == "sensors" and p[3] in ("buttonevent", "expectedrotation"):
            out.append(p[1])
    return out
