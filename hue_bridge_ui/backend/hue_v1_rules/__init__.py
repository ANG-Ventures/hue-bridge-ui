"""`HueV1RulesBackend`: the v0.1 `AutomationBackend`.

Rules + CLIP memory sensors only. `compile()` is pure (see `compiler.py`); every write goes
through `BridgeWriter`: `install` = one `execute`, `uninstall` = the receipt's `revert`.

  * partial install: the moment an install raises, its receipt gets a durable
    `cleanup_pending: true` marker, THEN the rollback runs; the marker is cleared only once every
    create is confirmed gone. A plan the process died in is closed by the writer's reconciler as
    `recovered` and marked by the next `reap_partial()`. The reap set is the marker, nothing else.
  * install re-runs the cycle check against a fresh read of the bridge, under the writer's lock,
    so two plans compiled against one view (or a foreign rule edited since compile) cannot loop.
  * `check_drift()`: an installed rule that someone else edited (or whose target is no longer
    ours/shared-state) raises `target_drift` and is disabled through the writer; never deleted.
  * IDENTITY: "resource X is receipt R's" iff X's LIVE tag equals the tag R
    recorded for that create (`core.tag.creating_op`). The bridge reuses ids; no decision here
    (outstanding, cleanup, drift, target validation, inspect) reads an id as ownership. Every write
    to one of our resources carries `expect_tag`, so the writer refuses it if the id was reused.
  * every `execute` is strict: a delete or disable that does not verify raises
    `WriteUnverified` and the caller stops.
"""

from __future__ import annotations

import functools
import inspect
import os
import threading
import time
import weakref
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime
from typing import Any, TypeVar
from dataclasses import dataclass, replace

from hue_bridge_ui.backend import BridgeView, CompiledPlan, CompileError, Reason, ReceiptSnapshot
from hue_bridge_ui.backend.hue_v1_rules.compiler import check_cycles, compile_automation
from hue_bridge_ui.capacity import CapacityRow, capacity_rows
from hue_bridge_ui.core.address import REF_PREFIX, Address, Class, Resource, canonical, parse
from hue_bridge_ui.core.ownership import Ownership, classify
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, Receipt, ReceiptOp, RecoveredClaim, landed_create
from hue_bridge_ui.core.refs import RefsError, check_targets, refs, schedule_command_locator
from hue_bridge_ui.core.tag import creating_op, recorded_tag, tag_of
from hue_bridge_ui.core.volatility import Role, volatile_fields
from hue_bridge_ui.model.automation import Automation
from hue_bridge_ui.schedules import ScheduleAlert, schedule_alerts
from hue_bridge_ui.writer.diff import changed_paths
from hue_bridge_ui.writer.errors import Code, WriteFailed, WriteRefused, WriteUnverified
from hue_bridge_ui.writer.writer import BridgeWriter, Op, Plan, bridge_read, referrer_identity, subst_refs
from hue_bridge_ui.config import owner

__all__ = ["PAGE_VIEW_ENV", "Drift", "HueV1RulesBackend", "forget_views", "page_reads", "page_view_max_age",
           "to_writer_plan"]

AlertHook = Callable[[str, str, str], None]

# ------------------------------------------------------------------ kept page views
# A GET page may reuse a bridge view read at most PAGE_VIEW_MAX_AGE_S ago, but only inside `page_reads()`. Every
# other read (install, preview-for-write, drift, sequences' budget, uninstall) is fresh, and only a page read
# stores a view, so a write path never leaves one behind. `forget_views()` drops kept views: the web app calls it
# after every write request, install/uninstall here call it when they finish. Kept per BridgeWriter, so the
# program backend and the sequence service's backend (one writer per bridge) share one view.
PAGE_VIEW_ENV = "HUE_BRIDGE_UI_PAGE_VIEW_MAX_AGE_S"  # kill switch: 0 = every page reads the bridge fresh
PAGE_VIEW_MAX_AGE_S = 5.0
_page = ContextVar("hue_bridge_ui_page_reads", default=False)
_kept: weakref.WeakKeyDictionary[BridgeWriter, tuple[float, BridgeView]] = weakref.WeakKeyDictionary()
_kept_lock = threading.Lock()
_kept_gen = 0  # bumped by every forget: a read that started before a forget never stores its view
_clock: Callable[[], float] = time.monotonic


def page_view_max_age() -> float:
    """Seconds a page may reuse a kept view: the env value clamped to 0..5, 5 when unset; unreadable = 0 (fresh)."""
    raw = os.environ.get(PAGE_VIEW_ENV)
    if raw is None or not raw.strip():
        return PAGE_VIEW_MAX_AGE_S
    try:
        v = float(raw)
    except ValueError:
        return 0.0
    return min(max(v, 0.0), PAGE_VIEW_MAX_AGE_S) if v == v else 0.0


@contextmanager
def page_reads() -> Iterator[None]:
    """Mark the reads inside as a GET page's: they may reuse (and refresh) a kept view."""
    tok = _page.set(True)
    try:
        yield
    finally:
        _page.reset(tok)


def forget_views(bridge: str | None = None) -> None:
    """Drop the kept view of `bridge` (every bridge when None)."""
    global _kept_gen
    with _kept_lock:
        _kept_gen += 1
        for w in list(_kept):
            if bridge is None or w.bridge_id == bridge.upper():
                del _kept[w]


_F = TypeVar("_F", bound=Callable[..., Any])


def _forgets(bridge_of: Callable[[Any], str]) -> Callable[[_F], _F]:
    """The decorated write drops the bridge's kept view when it returns or raises (it may have written). Every argument
    passes through unchanged; the bridge comes from the write's first parameter, given by position or by keyword."""
    def deco(fn: _F) -> _F:
        sig = inspect.signature(fn)
        first = list(sig.parameters)[1]  # after self

        @functools.wraps(fn)
        def run(*a: Any, **k: Any) -> Any:
            try:
                return fn(*a, **k)
            finally:
                try:
                    bound = sig.bind_partial(*a, **k).arguments
                except TypeError:  # the call itself was malformed: fn raised it already
                    bound = {}
                if first in bound:
                    forget_views(bridge_of(bound[first]))
                else:
                    forget_views()
        return run  # type: ignore[return-value]
    return deco


_CLASSES = (Class.lights, Class.groups, Class.scenes, Class.rules, Class.schedules, Class.sensors,
            Class.resourcelinks)
_RULE_STRUCTURE = ("name", "status", "conditions", "actions")


def _bridge_time(v: object) -> datetime | None:
    try:
        return datetime.strptime(str(v)[:19], "%Y-%m-%dT%H:%M:%S") if isinstance(v, str) else None
    except ValueError:
        return None


def to_writer_plan(plan: CompiledPlan) -> Plan:
    """A compiled plan is creates only (`PlanOp`); anything else is a compiler defect."""
    if any(o.kind is not OpKind.create for o in plan.ops):
        raise ValueError("compiled plan carries a non-create op")
    return Plan(plan.bridge_id, plan.automation_id,
                tuple(Op(OpKind.create, o.addr, dict(o.body)) for o in plan.ops), dict(plan.source_snapshot))


def _named(body: Mapping[str, Any]) -> set[str]:
    """Every resource (canonical `/<class>/<id>`) a rule's condition or action addresses name, read leniently so a
    foreign or dead rule of any shape counts (an `/api/<user>` prefix is dropped)."""
    out: set[str] = set()
    for key in ("conditions", "actions"):
        for x in body.get(key) or []:
            a = x.get("address") if isinstance(x, Mapping) else None
            if not isinstance(a, str):
                continue
            parts = [p for p in a.split("/") if p]
            if len(parts) > 2 and parts[0] == "api" and parts[2] in {c.value for c in _CLASSES}:
                parts = parts[2:]
            if len(parts) >= 2 and parts[0] in {c.value for c in _CLASSES}:
                out.add(canonical(Address(Class(parts[0]), parts[1])))
    return out


def poisoned_ids(view: BridgeView, w: BridgeWriter) -> dict[str, dict[str, str]]:
    """resource -> {foreign rule naming it -> that rule's identity}, read before an install's first create. The
    bridge reuses freed ids, and a foreign rule (a `resourcedeleted` one included) that still names an id would
    point at whatever we create there: on a test bridge two dead rules named a sensor id that became our memory sensor
    and blocked its delete. Such an id is poisoned for our creates. The map rides in the PLAN's
    snapshot, so it is journaled with the first intent, before the first create."""
    ctx = w.ctx(view.resources)
    out: dict[str, dict[str, str]] = {}
    for (cls, rid), res in sorted(view.resources.items(), key=lambda kv: (kv[0][0].value, kv[0][1])):
        if cls is not Class.rules or classify(res, ctx).ownership in (Ownership.ours, Ownership.ours_pending):
            continue
        for a in _named(res.body):
            out.setdefault(a, {})[canonical(Address(Class.rules, rid))] = referrer_identity(res)
    return out


def _check_ref_tags(plan: CompiledPlan, view: BridgeView) -> None:
    for addr, want in (plan.source_snapshot.get("ref_tags") or {}).items():
        live = view.get(parse(addr))
        if live is None or tag_of(live) != want:
            raise CompileError(Reason.MISSING, f"{addr}: no longer the resource compiled against (tag {want})")


@dataclass(frozen=True, slots=True)
class Drift:
    receipt_id: str
    rule: str  # canonical address
    fields: tuple[str, ...]
    reason: str  # edited | target
    disabled: bool
    detail: str = ""


class HueV1RulesBackend:
    def __init__(self, writers: Mapping[str, BridgeWriter], *, principal: str | None = None,
                 alert: AlertHook | None = None) -> None:
        self.writers = {k.upper(): v for k, v in writers.items()}
        self.principal = owner() if principal is None else principal
        self._alert = alert or (lambda k, b, d: None)

    # ------------------------------------------------------------------ reads (I/O)
    def view(self, bridge: str) -> BridgeView:
        """Read everything `compile()` needs, once. The only I/O on the compile path. Inside `page_reads()` a view
        read under `page_view_max_age()` seconds ago is returned instead (GET pages only, never a write path)."""
        w = self.writer(bridge)
        page = _page.get() and page_view_max_age() > 0
        if page:
            with _kept_lock:
                hit, gen = _kept.get(w), _kept_gen
            if hit is not None and _clock() - hit[0] < page_view_max_age():
                return hit[1]
            started = _clock()
        full = bridge_read(w.reader.full)
        res = {(c, str(i)): Resource(c, str(i), b) for c in _CLASSES for i, b in (full.get(c.value) or {}).items()}
        caps = bridge_read(w.reader.capabilities)
        by: dict[tuple[str, Class, str], Receipt] = {}
        for bid, cls, id_, rid in w.store.created_rows():
            r = w.store.get(rid)
            if r is not None:
                by[(bid, Class(cls), id_)] = r
        lt = (full.get("config") or {}).get("localtime")
        utc = (full.get("config") or {}).get("UTC")
        view = BridgeView(w.bridge_id, res, caps, frozenset({w.reader.our_token}), ReceiptSnapshot(by),
                          str(lt) if lt else "", w.sched_token, adoptions=w.store, utc=str(utc) if utc else "")
        if page:
            with _kept_lock:
                if _kept_gen == gen:  # no write forgot this bridge while it was being read
                    _kept[w] = (started, view)
        return view

    def writer(self, bridge: str) -> BridgeWriter:
        w = self.writers.get(bridge.upper())
        if w is None:
            raise KeyError(f"no writer for bridge {bridge}")
        return w

    # ------------------------------------------------------------------ protocol
    def compile(self, source: Automation, view: BridgeView) -> CompiledPlan:
        return compile_automation(source, view)

    @_forgets(lambda plan: str(plan.bridge_id))
    def install(self, plan: CompiledPlan, *, prefix: tuple[Op, ...] = (),
                snapshot: Mapping[str, Any] | None = None) -> Receipt:
        """`prefix`: writer ops that run first in the SAME plan (the import's adopt +
        disable ops, one WAL); `snapshot` adds to the plan's source snapshot (the import id)."""
        w = self.writer(plan.bridge_id)
        k = len(prefix)  # writer op index = compiled op index + k
        rules = {o.addr.id[len("$ref:"):]: o.body for o in plan.ops if o.addr.cls is Class.rules}
        first_rule = next((i + k for i, o in enumerate(plan.ops) if o.addr.cls is Class.rules), None)

        rule_ops = {i + k: o for i, o in enumerate(plan.ops) if o.addr.cls is Class.rules}
        sched_ops = {i + k: o for i, o in enumerate(plan.ops) if o.addr.cls is Class.schedules}
        poisoned: dict[str, dict[str, str]] = {}
        hit: dict[str, list[str]] = {}  # poisoned ids this install was handed -> the foreign rules naming them

        def check_poison(created: list[str]) -> None:
            """Refuse the moment a create lands on a poisoned id. `created`: the
            canonical resources this install has made so far."""
            for a in created:
                if a in poisoned:
                    hit[a] = sorted(poisoned[a])
            if hit:
                a = sorted(hit)[0]
                raise CompileError(Reason.ID_POISONED, f"the bridge gave this install {a}, which "
                                                       f"{', '.join(hit[a])} still name(s)")

        def depends(body: Mapping[str, Any]) -> list[Address]:
            """Every resource a rule body reads or writes that this rule depends on BY IDENTITY: its own
            memory sensors (`$ref`) and the concrete tagged resources recorded in `ref_tags`."""
            try:
                rr = refs(Resource(Class.rules, "0", dict(body)))
            except RefsError:
                return []
            return sorted({x.addr.resource for x in rr}, key=canonical)

        def concrete(i: int, made: Mapping[str, tuple[str, str]]) -> None:
            """Before EVERY rule POST: each memory sensor that rule
            names must still carry the tag its create recorded, and each concrete tagged resource it
            names must still carry its compile-time tag (a sensor replaced since
            its readback would make the rule write someone else's). Before the FIRST rule POST also
            substitute the real ids and run the cycle check on the CONCRETE rules against a fresh read,
            still under the writer's lock. Any failure aborts the plan here."""
            sop = sched_ops.get(i)
            if sop is not None:
                # before a schedule POST too: the clock sensor its command writes must still
                # carry the tag its create recorded, else the schedule would tick someone else's sensor
                loc = schedule_command_locator(sop.body or {})
                if loc is not None and loc.sensor.startswith(REF_PREFIX) and loc.sensor in made:
                    id_, want_s = made[loc.sensor]
                    live_s = w._read(Address(Class.sensors, id_))
                    have_s = None if live_s is None else tag_of(Resource(Class.sensors, id_, live_s))
                    if have_s != want_s:
                        raise CompileError(Reason.MISSING, f"{loc.sensor} -> /sensors/{id_}: no longer this "
                                                           f"install's (live tag {have_s})")
                return
            op = rule_ops.get(i)
            if op is None:
                return
            ref_tags = plan.source_snapshot.get("ref_tags") or {}
            for a in depends(op.body):
                want: str | None
                if a.is_ref:
                    if a.id not in made:
                        continue  # a sensor of this plan not created yet cannot be named; writer refuses
                    id_, want = made[a.id]
                    live_body = w._read(Address(a.cls, id_))
                    where = f"{a.id} -> /{a.cls.value}/{id_}"
                else:
                    want = ref_tags.get(canonical(a))
                    if want is None:
                        # Imported scenes are deliberately untagged. Their prefix adoption must still hold
                        # on this per-rule read, not just in the plan's earlier virtual ownership overlay.
                        held = w.store.adoption(w.bridge_id, a.cls, a.id)
                        # The store projects prefix adoptions only when this whole install closes. At a
                        # rule gate, earlier prefix ops already verified; compare their install-time images.
                        if held is None:
                            from hue_bridge_ui.writer.writer import _intended
                            adopt_op = next((o for o in prefix if o.kind is OpKind.adopt
                                             and o.addr.resource == a), None)
                            if adopt_op is not None:
                                held = _intended(adopt_op, v0.get(a))
                        if held is not None:
                            from hue_bridge_ui.core.adopt import adoption_legs
                            body_now = w._read(a)
                            if body_now is None or adoption_legs(Resource(a.cls, a.id, body_now), held):
                                raise CompileError(Reason.MISSING, f"{canonical(a)}: adopted dependency drift")
                        continue
                    live_body = w._read(a)
                    where = canonical(a)
                have = None if live_body is None else tag_of(Resource(a.cls, a.id, live_body))
                if have != want:
                    raise CompileError(Reason.MISSING, f"{where}: no longer this install's (live tag {have})")
            if i != first_rule:
                return
            view = self.view(plan.bridge_id)
            _check_ref_tags(plan, view)
            sens = {k: v for k, (v, _) in made.items()}
            check_cycles({sym: subst_refs(dict(body), sens) for sym, body in rules.items()}, view)

        with w.lock:  # check-then-write: no other write lands between the cycle check and the install
            v0 = self.view(plan.bridge_id)
            check_cycles(rules, v0)  # symbolic: refuses before anything is written
            # the plan's ref tags were captured at COMPILE; a plan without them is
            # refused, never filled in from the install-time view
            if not isinstance(plan.source_snapshot.get("ref_tags"), Mapping):
                raise CompileError(Reason.MISSING, "plan carries no compile-time ref_tags")
            _check_ref_tags(plan, v0)
            made_cls = {o.addr.cls.value for o in plan.ops}
            poisoned.update({a: m for a, m in poisoned_ids(v0, w).items() if a.split("/")[1] in made_cls})
            # the pre-install referrer map is part of the PLAN: the writer journals the plan's
            # snapshot with its first intent, before the first create, so a crash or an unsettled entry still
            # leaves the reap the map; nothing is annotated after the fact
            wp = to_writer_plan(plan)
            wp = replace(wp, ops=tuple(prefix) + wp.ops, source_snapshot={**wp.source_snapshot, **(snapshot or {})})
            wp = replace(wp, source_snapshot={**wp.source_snapshot, "poisoned": poisoned}, cleanup_on_failure=True)
            made_ids: list[str] = []

            def after_create(i: int, created_id: str) -> None:
                # inside the writer, after each create is journaled and BEFORE the plan closes:
                # a poisoned id, the FINAL create's included, closes the plan failed + `cleanup_pending` in one record
                made_ids.append(canonical(Address(wp.ops[i].addr.cls, created_id)))
                check_poison(made_ids)

            try:
                return w.execute(wp, principal=self.principal, gate=concrete, after_create=after_create)
            except WriteFailed as e:
                cyc = e.__cause__ if isinstance(e.__cause__, CompileError) else None
                if w.store.get(e.receipt_id) is None:
                    # unsettled: the plan is still open in the journal; the reconciler closes it as
                    # `recovered` + `cleanup_pending` on the next open and `reap_partial()` cleans it
                    self._alert("install_cleanup_failed", w.bridge_id, f"{e.receipt_id}: unsettled; reap after reopen")
                    raise
                # the failed receipt was CLOSED with `cleanup_pending: true` in one journal record
                # a crash from here on leaves it marked for reap_partial
                left = ""
                try:
                    self._cleanup(w, e.receipt_id)
                except (WriteRefused, WriteFailed) as c:
                    self._alert("install_cleanup_failed", w.bridge_id, f"{e.receipt_id}: {c}; reap_partial retries")
                    left = f"; removal NOT finished, still installed and retried: {c}"
                if cyc is not None:
                    # CYCLE / ID_POISONED on the concrete ids; a removal that did not finish is said, never hidden
                    #
                    raise (CompileError(cyc.reason, cyc.detail + left) if left else cyc) from None
                raise

    @_forgets(lambda receipt: str(receipt.bridge_id))
    def uninstall(self, receipt: Receipt) -> Receipt:
        """Revert the install, refusing first (DEPENDENCY, naming the referrer) when any resource
        outside the uninstall plan, ours or foreign, still references something it would delete. Another app's
        resourcelink naming one of them refuses `reverse_ref_link` (REVERSE_REF_LINK), naming that
        bundle; nothing is changed either way. The revert then deletes our bundle first (it is the install's last
        create), then the rules, then the sensors (the inverse runs the creates in reverse)."""
        w = self.writer(receipt.bridge_id)
        with w.lock:
            r = w.store.get(receipt.receipt_id) or receipt
            view = self.view(receipt.bridge_id)
            mine = {(o.addr.cls, o.addr.id) for o in r.ops if landed_create(o)
                    and self._is_its(view, r, o.addr.resource)}
            hits, links = [], []
            ctx = view.ctx()
            for (cls, id_), res in sorted(view.resources.items(), key=lambda kv: (kv[0][0].value, kv[0][1])):
                if (cls, id_) in mine:
                    continue
                try:
                    rr = refs(res)
                except RefsError:
                    continue
                named = [f"{cls.value}/{id_} {x.where} -> {canonical(x.addr.resource)}" for x in rr
                         if (x.addr.cls, x.addr.id) in mine]
                if named and cls is Class.resourcelinks and \
                        classify(res, ctx).ownership not in (Ownership.ours, Ownership.ours_pending):
                    links.append(f"{named[0].split(' ', 1)[0]} ({str(res.body.get('name') or '')[:32]!r}): "
                                 + ", ".join(n.split(" -> ", 1)[1] for n in named))
                hits += named
            if links:
                raise WriteRefused(Code.OWNERSHIP, "reverse_ref_link", "; ".join(links))
            if hits:
                raise WriteRefused(Code.DEPENDENCY, "dependency", "; ".join(hits))
            return w.revert(r.receipt_id, principal=self.principal)

    def inspect(self, bridge: str, view: BridgeView | None = None) -> list[Receipt | RecoveredClaim]:
        """`view`: a read of this bridge the caller already holds (a page's one view); else read it now."""
        w = self.writer(bridge)
        view = view if view is not None else self.view(bridge)
        ctx = view.ctx()
        out: list[Receipt | RecoveredClaim] = []
        recs = self._receipts(w)
        # an install is listed while it is installed (not reverted, not a cleaned partial) or while
        # anything still carrying one of its tags is on the bridge (a partial revert/cleanup)
        out += [r for r in recs if r.automation_id.startswith("auto:")
                and (self._outstanding(view, r) or self._installed(recs, r))]
        for (cls, id_), res in sorted(view.resources.items(), key=lambda kv: (kv[0][0].value, kv[0][1])):
            if cls in (Class.rules, Class.sensors) and classify(res, ctx).ownership is Ownership.recovered_claim:
                t = tag_of(res)
                if t is not None:
                    out.append(RecoveredClaim(w.bridge_id, Address(cls, id_), t))
        return out

    @staticmethod
    def _receipts(w: BridgeWriter) -> list[Receipt]:
        return [r for r in (w.store.get(rid) for rid, bid, _ in w.store.all_rows() if bid == w.bridge_id)
                if r is not None]

    @staticmethod
    def _is_its(view: BridgeView, r: Receipt, addr: Address) -> ReceiptOp | None:
        """THE identity question, asked of the LIVE bridge: the create of `r` that the resource at
        `addr` is, by its live tag (`core.tag.creating_op`). None = gone, or the id now holds some
        other create (ours or not). Never answered from the id."""
        live = view.get(addr)
        if live is None:
            return None
        op = creating_op(live, r)
        return op if op is not None and op.addr.resource == addr else None

    @staticmethod
    def _installed(recs: list[Receipt], r: Receipt) -> bool:
        """`r` has not been reverted and is not a partial install whose cleanup finished."""
        if r.source_snapshot.get("cleanup_pending") is False:
            return False
        return not any(x.source_snapshot.get("reverts") == r.receipt_id and x.ops and
                       all(o.outcome is OpOutcome.ok for o in x.ops) for x in recs)

    def _outstanding(self, view: BridgeView, r: Receipt) -> list[Address]:
        """The creates of `r` still on the bridge AS ITS OWN (live tag = its recorded tag)."""
        return [o.addr.resource for o in r.ops if landed_create(o)
                and self._is_its(view, r, o.addr.resource) is not None]

    def capacity(self, bridge: str) -> list[CapacityRow]:
        return capacity_rows(bridge_read(self.writer(bridge).reader.capabilities))

    # ------------------------------------------------------------------ partial installs
    def _cleanup(self, w: BridgeWriter, receipt_id: str) -> list[Address]:
        """Delete exactly the creates of `receipt_id` that are still live and still ITS OWN, rules
        first, then clear its `cleanup_pending` marker once every
        create is confirmed gone (no `unknown` create left, nothing outstanding).

        `unknown` creates are resolved FIRST: a lost-response POST that has
        since landed is claimed, then deleted like any other. Never a forced revert of the whole
        receipt: an id the bridge has since reused for another install is not this receipt's. Each
        delete is its own plan; the first failure stops the run (a sensor is never deleted while a
        rule of ours that reads it is still on the bridge) and the marker stays for the next reap."""
        r = w.store.get(receipt_id)
        if r is None:
            return []
        if any(o.kind is OpKind.create and o.outcome is OpOutcome.unknown for o in r.ops):
            w.resolve_unknown()
            r = w.store.get(receipt_id) or r
        # dependencies: an unresolved rule create may still land, and its body
        # names this receipt's sensors by id. Until it is resolved (and then deleted, rules first),
        # every sensor of the receipt stays, so a reused id can never become its target.
        # A schedule create names its clock sensor the same way.
        rule_pending = any(o.kind is OpKind.create and o.outcome is OpOutcome.unknown
                           and o.addr.cls in (Class.rules, Class.schedules) for o in r.ops)
        view = self.view(w.bridge_id)
        tags = {o.addr.resource: recorded_tag(o) for o in r.ops if landed_create(o)}
        # our bundle first (it links the rest), then rules, then what they read
        todo = sorted((a for a in self._outstanding(view, r)
                       if not (rule_pending and a.cls is Class.sensors)),
                      # bundle, rules, then schedules (a clock schedule's command names its sensor), sensors last
                      key=lambda a: (a.cls is not Class.resourcelinks, a.cls is not Class.rules,
                                     a.cls is Class.sensors))
        errors: list[str] = []
        for addr in todo:
            try:
                # strict: a delete that does not verify stops the run, and the
                # writer refuses it outright if the id no longer carries this create's tag
                w.execute(Plan(w.bridge_id, f"reap:{r.automation_id}",
                               (Op(OpKind.delete, addr, expect_tag=tags[addr]),), {"reaps": receipt_id}),
                          principal=self.principal, confirm=f"delete {canonical(addr)}")
            except (WriteRefused, WriteFailed) as e:
                errors.append(f"{canonical(addr)}: {e}")
                break
        if errors:
            raise WriteFailed("; ".join(errors), receipt_id)
        unresolved = any(o.kind is OpKind.create and o.outcome is OpOutcome.unknown for o in r.ops)
        if not unresolved and not self._outstanding(self.view(w.bridge_id), r):
            w.annotate(receipt_id, {"cleanup_pending": False})
        return todo

    def reap_partial(self, bridge: str) -> list[str]:
        """Finish the cleanup of every install whose receipt says `cleanup_pending: true`. An install the process died in (`recovered`, closed by the
        writer's reconciler) is marked first. Derived from the STORE, so it holds across any number
        of restarts. Returns the receipts whose marker this call cleared. Idempotent."""
        w = self.writer(bridge)
        for r in self._receipts(w):
            if r.automation_id.startswith("auto:") and r.source_snapshot.get("recovered") \
                    and "cleanup_pending" not in r.source_snapshot:
                w.annotate(r.receipt_id, {"cleanup_pending": True})
        done: list[str] = []
        for r in sorted(self._receipts(w), key=lambda r: r.created_at):
            if r.source_snapshot.get("cleanup_pending") is not True:
                continue
            try:
                self._cleanup(w, r.receipt_id)
            except WriteFailed as e:
                self._alert("install_cleanup_failed", w.bridge_id, f"{r.receipt_id}: {e}; retried next reap")
                continue
            after = w.store.get(r.receipt_id)
            if after is not None and after.source_snapshot.get("cleanup_pending") is False:
                done.append(r.receipt_id)
        return done

    def _our_disable(self, w: BridgeWriter, install: Receipt, addr: Address) -> Mapping[str, object] | None:
        """The post-image of the latest drift-disable THIS backend wrote on `addr` for `install`."""
        best: Receipt | None = None
        for r in self._receipts(w):
            if r.automation_id == f"drift:{install.automation_id}" and r.source_snapshot.get("receipt") == \
                    install.receipt_id and r.source_snapshot.get("drift") == canonical(addr) and \
                    any(o.outcome is OpOutcome.ok for o in r.ops) and (best is None or r.created_at > best.created_at):
                best = r
        if best is None:
            return None
        return next((o.post_image for o in best.ops if o.outcome is OpOutcome.ok and o.post_image is not None), None)

    # ------------------------------------------------------------------ schedules
    def check_schedules(self, bridge: str) -> list[ScheduleAlert]:
        """`schedule_key_stale` / `schedule_key_missing` / `missed_fire` over a fresh read (LOUD, each one
        alerted). The whitelist readback decides key presence: a schedule whose key left the whitelist still
        fires (measured on a bridge), so a missed fire never stands in for it."""
        w = self.writer(bridge)
        view = self.view(bridge)
        full = bridge_read(w.reader.full)
        cfg = full.get("config") or {}
        utc, local = _bridge_time(cfg.get("UTC")), _bridge_time(cfg.get("localtime"))
        if utc is None or local is None:
            self._alert("schedule_check_failed", w.bridge_id, "bridge reported no UTC/localtime")
            return []
        w.reader.refresh_whitelist()
        out = schedule_alerts(view.resources, view.ctx(), current=w.sched_token,
                              whitelist=w.reader.whitelist_generations, utc_now=utc,
                              utc_minus_local_s=round((utc - local).total_seconds()))
        for a in out:
            self._alert(a.kind, w.bridge_id, f"{a.schedule} {a.detail}".strip())
        return out

    # ------------------------------------------------------------------ drift (alert)
    def check_drift(self, bridge: str, *, disable: bool = True) -> list[Drift]:
        w = self.writer(bridge)
        view = self.view(bridge)
        ctx = view.ctx()
        out: list[Drift] = []
        for item in self.inspect(bridge):
            if not isinstance(item, Receipt):
                continue
            for op in item.ops:
                if not landed_create(op) or op.addr.cls is not Class.rules:
                    continue
                if op.post_image is None:
                    continue
                live = view.get(op.addr.resource)
                if self._is_its(view, item, op.addr.resource) is None:
                    if live is not None and tag_of(live) is None and all(
                            k in live.body and live.body[k] == op.post_image.get(k) for k in ("created", "owner")):
                        if live.body.get("created") is not None:
                            # our rule (same creation stamp), its tag stripped: identity is lost, so it
                            # is not ours to write. Alert only, never disable. Another app's
                            # rule at a reused id has another stamp and is left alone
                            d = Drift(item.receipt_id, canonical(op.addr), ("name",), "edited", False,
                                      "tag removed: not disabled: foreign (identity lost)")
                            self._alert("target_drift", w.bridge_id, f"{d.rule} (edited: name) {d.detail}")
                            out.append(d)
                    continue  # gone, or the id now holds another create (by its live tag): never judged
                assert live is not None
                post = {k: op.post_image.get(k) for k in _RULE_STRUCTURE}
                now = {k: live.body.get(k) for k in _RULE_STRUCTURE}
                ign = volatile_fields(live, Role.revert_preflight)
                ours_off = self._our_disable(w, item, op.addr.resource) if now.get("status") == "disabled" else None
                if ours_off is not None:
                    # disabled BY US (a drift receipt of this install): alerted then; quiet unless
                    # someone changed it again since (judged against what our disable left)
                    after = {k: ours_off.get(k) for k in _RULE_STRUCTURE}
                    if not changed_paths(after, now, ign):
                        continue
                # a disable nobody here wrote is drift like any other edit
                fields_ = tuple(changed_paths(post, now, ign))
                reason = "edited" if fields_ else ""
                detail = ""
                try:
                    viol = check_targets(live, ctx)
                except RefsError as e:
                    viol = []
                    reason, detail = "target", f"refs: {e.reason}"
                if viol:
                    reason = "target"
                    detail = "; ".join(f"{v.ref.where}->{canonical(v.ref.addr)} {v.reason}" for v in viol)
                # the install's OWN resources (its memory sensors) must still be ITS, by live tag: an
                # id the bridge handed to another install is "ours" to classify but not this rule's
                #
                own_ids = {(o.addr.cls, o.addr.id) for o in item.ops if landed_create(o)}
                try:
                    lrefs = refs(live)
                except RefsError:
                    lrefs = frozenset()
                lost = sorted({canonical(x.addr.resource) for x in lrefs if (x.addr.cls, x.addr.id) in own_ids
                               and self._is_its(view, item, x.addr.resource) is None})
                # a concrete reference THIS rule makes to ANOTHER automation's resource: still the one
                # installed against (each rule is judged by its own references only)
                mine = {canonical(x.addr.resource) for x in lrefs}
                for addr, want in (item.source_snapshot.get("ref_tags") or {}).items():
                    if addr not in mine:
                        continue
                    lv = view.get(parse(addr))
                    if lv is None or tag_of(lv) != want:
                        lost.append(addr)
                if lost:
                    reason = "target"
                    detail = (detail + "; " if detail else "") + f"own resource gone or reused: {','.join(lost)}"
                if not reason:
                    continue
                disabled = False
                if live.body.get("status") == "disabled":
                    # already off (by someone else, or by us and edited since): report, write nothing
                    detail = (detail + "; " if detail else "") + "already disabled; not written"
                    d = Drift(item.receipt_id, canonical(op.addr), fields_, reason, False, detail)
                    self._alert("target_drift", w.bridge_id, f"{d.rule} ({d.reason}: {','.join(fields_)}) {detail}")
                    out.append(d)
                    continue
                verdict = classify(live, ctx)
                if verdict.ownership is not Ownership.ours:
                    # a rename that dropped our tag (or a foreign owner) makes it foreign + conflict:
                    # forbids writing it, so alert only (never delete; never touch foreign)
                    detail = (detail + "; " if detail else "") + f"not disabled: {verdict.ownership.value} ({verdict.reason})"
                elif disable:
                    try:
                        # strict: only a verified `ok` returns; a lost_race/unknown
                        # disable raises WriteUnverified, so the rule is never reported neutralised
                        dr = w.execute(Plan(w.bridge_id, f"drift:{item.automation_id}",
                                            (Op(OpKind.modify, op.addr, {"status": "disabled"},
                                                expect_tag=recorded_tag(op)),),
                                            {"drift": canonical(op.addr), "receipt": item.receipt_id}),
                                       principal=self.principal)
                        dop = dr.ops[0]
                        disabled = dop.post_image is not None and dop.post_image.get("status") == "disabled"
                        if not disabled:
                            detail = (detail + "; " if detail else "") + "disable_failed: readback not disabled"
                    except WriteUnverified as e:
                        bad = getattr(e.receipt, "ops", ())
                        detail = (detail + "; " if detail else "") + \
                            f"disable_failed: {bad[0].outcome.value if bad else 'unknown'}"
                    except (WriteRefused, WriteFailed) as e:
                        detail = (detail + "; " if detail else "") + f"disable_failed: refused: {e}"
                d = Drift(item.receipt_id, canonical(op.addr), fields_, reason, disabled, detail)
                if disable and verdict.ownership is Ownership.ours and not disabled:
                    self._alert("disable_failed", w.bridge_id, f"{d.rule}: {detail}")
                self._alert("target_drift", w.bridge_id,
                            f"{d.rule} ({d.reason}{': ' + ','.join(fields_) if fields_ else ''}) "
                            f"{'disabled' if disabled else 'NOT disabled'} {detail}".strip())
                out.append(d)
        return out

