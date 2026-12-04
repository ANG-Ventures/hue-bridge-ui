"""The three CLASSES, not the instances. Each test is RED before its fix.

  1  identity by creation tag, never by bridge id (including id reuse)
  2  execute() strict by default
  3  compile-time completeness
"""

from __future__ import annotations

import ast
import inspect
import random
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.backend import CompileError, Reason
from hue_bridge_ui.backend.hue_v1_rules.compiler import compile_automation
from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, Receipt, ReceiptOp, RecordKind, next_record
from hue_bridge_ui.core.tag import creating_op, make_tag, recorded_tag, tag_for, tag_of
from hue_bridge_ui.model.automation import (
    Automation, Behavior, Button, Dark, DarkIs, GroupPower, Presence, Raw, RunAutomation, SetGroup, SetVirtual,
    Virtual, VirtualValue,
)
from hue_bridge_ui.writer import writer as wm
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import Code, WriteFailed, WriteRefused, WriteUnverified
from hue_bridge_ui.writer.journal import ReceiptStore, receipt_to_json
from hue_bridge_ui.writer.writer import Op, Plan
from tests.conftest import live_tag
from tests._fixtures import REPO
from tests.compiler.test_install import R, _plan, _sw, r  # noqa: F401  (r is the fixture)
from tests.compiler.test_model_detached_json import _view


def _rule_ids(rec: Receipt) -> list[str]:
    return [o.addr.id for o in rec.ops if o.kind is OpKind.create and o.addr.cls is Class.rules]


def _sensor_ids(rec: Receipt) -> list[str]:
    return [o.addr.id for o in rec.ops if o.kind is OpKind.create and o.addr.cls is Class.sensors]


def _mem(sw: str, aid: str) -> Automation:
    return Automation(aid, aid, (Behavior(Button(sw, 1), (SetVirtual("@m", 1),)),), virtuals=(Virtual("m"),))


# ======================================================================== 1  identity
def test_every_create_records_its_own_tag(r: R) -> None:
    rec = r.be.install(_plan(r, _mem(_sw(r), "a")))
    creates = [(i, o) for i, o in enumerate(rec.ops) if o.kind is OpKind.create]
    assert len(creates) == 3  # sensor, rule, bundle
    for i, o in creates:
        assert o.tag == tag_for(rec.receipt_id, i), (i, o.tag)
        live = r.rb.dump[o.addr.cls.value][o.addr.id]
        assert tag_of(Resource(o.addr.cls, o.addr.id, live)) == o.tag
    assert len({o.tag for _, o in creates}) == 3
    assert tag_for("rc_x", 0) != tag_for("rc_x", 1) != tag_for("rc_y", 0)


def test_reused_id_is_not_the_receipts(r: R) -> None:
    sw = _sw(r)  # the predicate itself
    a = r.be.install(_plan(r, _mem(sw, "a")))
    sid = _sensor_ids(a)[0]
    r.rb.dump["sensors"].pop(sid)
    b = r.be.install(_plan(r, _mem(sw, "b")))
    assert sid in _sensor_ids(b), "the fake bridge must reuse the id for this test to mean anything"
    live = Resource(Class.sensors, sid, r.rb.dump["sensors"][sid])
    assert creating_op(live, a) is None and creating_op(live, b) is not None


def test_drift_catches_an_own_sensor_reused_by_another_install(r: R) -> None:
    sw = _sw(r)
    a = r.be.install(_plan(r, _mem(sw, "a")))
    sid = _sensor_ids(a)[0]
    r.rb.dump["sensors"].pop(sid)  # someone else deletes A's memory sensor
    b = r.be.install(_plan(r, _mem(sw, "b")))
    assert sid in _sensor_ids(b)
    drifts = r.be.check_drift(DEV_BRIDGE)
    mine = [d for d in drifts if d.receipt_id == a.receipt_id]
    assert len(mine) == 1 and mine[0].disabled and "reused" in mine[0].detail, drifts
    assert r.rb.dump["rules"][_rule_ids(a)[0]]["status"] == "disabled"
    assert all(r.rb.dump["rules"][x]["status"] == "enabled" for x in _rule_ids(b)), "B was touched"


def test_rejournal_never_replays_a_delete(tmp_path: Any) -> None:
    """R deleted /sensors/50 (ok) and had a create unknown. C then created /sensors/50. Resolving R's
    unknown create re-journals R; its old delete must not remove C's `created` row."""
    s = ReceiptStore(tmp_path / "s.db")
    a50 = Address(Class.sensors, "50")
    first = Receipt("rc_r", DEV_BRIDGE, "auto:r", "t0", "ace",
                    (ReceiptOp(a50, OpKind.delete, {"name": "x"}, None, OpOutcome.ok),
                     ReceiptOp(Address(Class.rules, "$ref:r0"), OpKind.create, None, None, OpOutcome.unknown,
                               None, tag_for("rc_r", 1))), {})
    c = Receipt("rc_c", DEV_BRIDGE, "auto:c", "t1", "ace",
                (ReceiptOp(a50, OpKind.create, None, {"name": "m " + tag_for("rc_c", 0)}, OpOutcome.ok, None,
                           tag_for("rc_c", 0)),), {})
    resolved = Receipt("rc_r", DEV_BRIDGE, "auto:r", "t0", "ace",
                       (first.ops[0], ReceiptOp(Address(Class.rules, "128"), OpKind.create, None, {"name": "r"},
                                                OpOutcome.ok, None, tag_for("rc_r", 1))), {})
    prev = None
    for rec in (first, c, resolved):
        prev = next_record(prev, RecordKind.write_log, {"receipt": receipt_to_json(rec)})
        s.apply(prev)
    rows = {(cls, i): rid for _, cls, i, rid in s.created_rows()}
    assert rows == {("sensors", "50"): "rc_c", ("rules", "128"): "rc_r"}, rows
    s.close()


def test_no_lifetime_reconstruction_left() -> None:  # the timestamp-ordered replay is deleted
    import hue_bridge_ui.backend.hue_v1_rules as be
    src = inspect.getsource(be)
    assert "_deleted_by_receipts" not in src and "created_at)" not in src.split("def reap_partial")[0]


def test_failed_install_at_a_twice_reused_id_is_cleaned(r: R) -> None:
    """The id was created and deleted by two earlier installs before a failed install lands at it.
    Its cleanup finds the sensor by its tag (no lifetime replay over earlier receipts)."""
    sw = _sw(r)
    a = r.be.install(_plan(r, _mem(sw, "a")))
    c_sid = _sensor_ids(a)[0]
    r.be.uninstall(a)  # A's sensor id is free again
    b = r.be.install(_plan(r, _mem(sw, "b")))  # B reuses it
    assert c_sid in _sensor_ids(b)
    r.be.uninstall(b)
    # an install of C fails after its sensor lands at the same reused id: cleanup must delete it
    r.rb.reject_next = lambda m, p, body: [{"error": {"type": 301, "address": p, "description": "full"}}] \
        if m == "POST" and p == "/rules" else None
    with pytest.raises(WriteFailed) as e:
        r.be.install(_plan(r, _mem(sw, "c")))
    r.rb.reject_next = None
    rec = r.w.store.get(e.value.receipt_id)
    assert rec is not None and c_sid in _sensor_ids(rec)
    assert r.ours_on_bridge() == [], "the late create at a reused id leaked"


def test_writer_refuses_a_write_whose_expected_tag_is_gone(r: R) -> None:
    a = r.be.install(_plan(r, _mem(_sw(r), "a")))
    rid = _rule_ids(a)[0]
    tag = recorded_tag(next(o for o in a.ops if o.addr.id == rid and o.addr.cls is Class.rules))
    r.rb.dump["rules"][rid]["name"] = "other ha:AAAAAA"  # the id now carries another create's tag
    for o in a.ops:  # our bundle links the rule; deleted in the Hue app, so the rule delete is judged on its tag
        if o.addr.cls is Class.resourcelinks:
            del r.rb.dump["resourcelinks"][o.addr.id]
    n = len(r.rb.writes)
    with pytest.raises(WriteRefused) as e:
        r.w.execute(Plan(DEV_BRIDGE, "x", (Op(OpKind.delete, Address(Class.rules, rid), expect_tag=tag),)),
                    principal="ace", confirm=f"delete /rules/{rid}")
    assert e.value.reason == "identity_mismatch"
    # and re-checked AFTER a gate: the swap happens between validation and the write
    r.rb.dump["rules"][rid]["name"] = "a r0 " + str(tag)

    def swap(i: int, made: Any) -> None:
        r.rb.dump["rules"][rid]["name"] = "other ha:AAAAAA"
    with pytest.raises(WriteFailed):
        r.w.execute(Plan(DEV_BRIDGE, "x", (Op(OpKind.delete, Address(Class.rules, rid), expect_tag=tag),)),
                    principal="ace", confirm=f"delete /rules/{rid}", gate=swap)
    assert rid in r.rb.dump["rules"] and len(r.rb.writes) == n, "a refused write reached the bridge"


# --------------------------------------------------------- property: random deletes + id reuse
_SPY_PLANS = ("reap:", "drift:", "revert:")


class _Spy:
    """Every PUT/DELETE the writer sends to a rule/sensor, judged at send time against the LIVE bridge:
    the resource must carry a tag that the receipt the plan acts for recorded for one of its creates."""

    def __init__(self, r: R) -> None:
        self.r = r
        self.plan: Plan | None = None
        self.bad: list[str] = []
        self.n = 0
        real_exec, real_send = r.w._execute, r.w._session.send

        def _execute(plan: Plan, **kw: Any) -> Receipt:
            self.plan = plan
            try:
                return real_exec(plan, **kw)
            finally:
                self.plan = None

        def send(method: str, path: str, body: Any = None) -> Any:
            parts = path.strip("/").split("/")
            if method in ("PUT", "DELETE") and parts[0] in ("rules", "sensors") and len(parts) >= 2:
                self.check(method, parts[0], parts[1])
            return real_send(method, path, body)
        r.w._execute = _execute  # type: ignore[method-assign]
        r.w._session.send = send  # type: ignore[method-assign]

    def check(self, method: str, cls: str, id_: str) -> None:
        self.n += 1
        p = self.plan
        live = self.r.rb.dump.get(cls, {}).get(id_)
        t = tag_of(Resource(Class(cls), id_, live)) if live is not None else None
        if p is None or t is None:
            self.bad.append(f"{method} /{cls}/{id_}: tag {t} plan {p and p.automation_id}")
            return
        snap = p.source_snapshot
        target = snap.get("reaps") or snap.get("reverts") or snap.get("receipt")
        rec = self.r.w.store.get(str(target)) if target else None
        if rec is None or creating_op(Resource(Class(cls), id_, live), rec) is None:
            self.bad.append(f"{method} /{cls}/{id_} (tag {t}) by {p.automation_id} for {target}: not its create")


@pytest.mark.parametrize("seed", range(12))
def test_property_random_deletes_and_id_reuse(r: R, seed: int) -> None:
    rnd = random.Random(seed)
    spy = _Spy(r)
    sw = _sw(r)
    installed: list[Receipt] = []
    foreign: dict[tuple[str, str], Any] = {}
    k = 0
    for _ in range(14):
        step = rnd.choice(["install", "install", "delete_ours", "foreign", "uninstall", "drift", "reap", "fail"])
        if step in ("install", "fail"):
            k += 1
            src = _mem(sw, f"p{k}") if rnd.random() < 0.6 else \
                Automation(f"p{k}", f"p{k}", (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),))
            if step == "fail":
                r.rb.reject_next = lambda m, p, b: [{"error": {"type": 301, "address": p, "description": "f"}}] \
                    if m == "POST" and p == "/rules" else None
            try:
                installed.append(r.be.install(_plan(r, src)))
            except (WriteFailed, CompileError):
                pass
            r.rb.reject_next = None
        elif step == "delete_ours":
            ours = r.ours_on_bridge()
            if ours:
                cls, id_ = rnd.choice(ours)
                r.rb.dump[cls].pop(id_)  # another app deletes one of our resources: its id is free
        elif step == "foreign":
            if rnd.random() < 0.5:
                sid = r.rb.add_sensor({"name": "foreign", "type": "CLIPGenericStatus", "uniqueid": f"f{k}",
                                       "modelid": "x", "swversion": "1", "manufacturername": "x"})
                foreign[("sensors", sid)] = None
            else:
                rid = str(max(int(x) for x in r.rb.dump["rules"]) + 1)  # the next id the bridge would hand out
                r.rb.dump["rules"][rid] = {"name": "foreign", "owner": "key:other", "status": "enabled",
                                           "recycle": False, "created": "x", "conditions": [], "actions": []}
                foreign[("rules", rid)] = None
        elif step == "uninstall" and installed:
            try:
                r.be.uninstall(installed.pop(rnd.randrange(len(installed))))
            except (WriteRefused, WriteFailed):
                pass
        elif step == "drift":
            r.be.check_drift(DEV_BRIDGE)
        elif step == "reap":
            r.be.reap_partial(DEV_BRIDGE)
        for key in foreign:
            foreign[key] = foreign[key] or dict(r.rb.dump[key[0]].get(key[1]) or {})
    r.be.reap_partial(DEV_BRIDGE)
    r.be.check_drift(DEV_BRIDGE)
    assert spy.bad == [], spy.bad
    for (cls, id_), body in foreign.items():
        now = r.rb.dump[cls].get(id_)
        skip = ("state", "lasttriggered", "timestriggered")
        assert now is not None and {k: v for k, v in now.items() if k not in skip} == \
            {k: v for k, v in (body or {}).items() if k not in skip}, f"foreign /{cls}/{id_} was touched"


# ======================================================================== 2  strict execute
def test_execute_is_strict_by_default() -> None:
    for fn in (wm.BridgeWriter.execute, wm.BridgeWriter.revert):
        assert inspect.signature(fn).parameters["allow"].default == frozenset(), fn


def test_unverified_reap_delete_stops_the_cleanup(r: R) -> None:
    src = Automation("u", "u", (Behavior(Button(_sw(r), 1), (SetVirtual("@m", 1),)),
                                Behavior(Button(_sw(r), 2), (SetVirtual("@m", 2),))), virtuals=(Virtual("m"),))
    r.rb.reject_next = lambda m, p, b: [{"error": {"type": 301, "address": p, "description": "f"}}] \
        if m == "POST" and p == "/rules" and sum(1 for x in r.rb.writes if x[0] == "POST" and x[1] == "/rules") > 1 \
        else None
    sess = r.w._session
    real = sess.send
    kept: dict[str, Any] = {}

    def send(method: str, path: str, body: Any = None) -> Any:
        if method == "DELETE" and path.startswith("/rules/") and not kept:
            rid = path.split("/")[2]
            kept[rid] = dict(r.rb.dump["rules"][rid])
            out = real(method, path, body)
            r.rb.dump["rules"][rid] = kept[rid]  # acked, but the rule is still there: not verified
            return out
        return real(method, path, body)
    sess.send = send  # type: ignore[method-assign]
    with pytest.raises(WriteFailed) as e:
        r.be.install(_plan(r, src))
    r.rb.reject_next = None
    rec = r.w.store.get(e.value.receipt_id)
    assert rec is not None and rec.source_snapshot.get("cleanup_pending") is True
    assert all(s in r.rb.dump["sensors"] for s in _sensor_ids(rec)), "cleanup went on after an unverified delete"
    assert any(k == "install_cleanup_failed" and "unverified" in d for k, _, d in r.alerts), r.alerts


def _bare_execute_calls(path: Path) -> list[str]:
    out = []
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in ast.walk(tree):
        if not isinstance(node, ast.Expr) or not isinstance(node.value, ast.Call):
            continue
        f = node.value.func
        if isinstance(f, ast.Attribute) and f.attr in ("execute", "revert") and \
                not (isinstance(f.value, ast.Attribute) and f.value.attr == "_db") and \
                any(k.arg == "allow" for k in node.value.keywords):
            out.append(f"{path.relative_to(REPO)}:{node.lineno}")
    return out


def test_no_allowed_outcome_is_ignored() -> None:
    """Static: a call that ALLOWS a non-ok outcome must read its receipt. A call that
    ignores its result is the strict default, which raises on anything but `ok`."""
    files = [*sorted((REPO / "hue_bridge_ui").rglob("*.py")), *sorted((REPO / "tests").rglob("*.py"))]
    hits = [h for p in files for h in _bare_execute_calls(p)]
    assert hits == [], hits


def test_allowed_lost_race_returns_the_receipt(r: R) -> None:
    rec = r.be.install(_plan(r, _mem(_sw(r), "a")))
    rid = _rule_ids(rec)[0]

    def race(m: str, p: str, b: Any) -> Any:
        if m == "PUT" and p == f"/rules/{rid}":
            r.rb.dump["rules"][rid]["status"] = "enabled"
            return [{"success": {f"/rules/{rid}/status": "disabled"}}]
        return None
    r.rb.reject_next = race
    plan = Plan(DEV_BRIDGE, "x", (Op(OpKind.modify, Address(Class.rules, rid), {"status": "disabled"}, expect_tag=live_tag(r.rb, Class.rules, rid)),))
    with pytest.raises(WriteUnverified) as e:
        r.w.execute(plan, principal="ace")
    assert e.value.receipt.ops[0].outcome is OpOutcome.lost_race  # type: ignore[attr-defined]
    got = r.w.execute(plan, principal="ace", allow=frozenset({OpOutcome.lost_race}))
    assert got.ops[0].outcome is OpOutcome.lost_race
    r.rb.reject_next = None


# ======================================================================== 3  completeness
def _sview(sensors: dict[str, str], rules: dict[str, dict[str, Any]] | None = None,
           schedules: dict[str, dict[str, Any]] | None = None) -> Any:
    v = _view({"82": ["8"]}, ["8"], rules)
    res = dict(v.resources)
    for sid, stype in sensors.items():
        res[(Class.sensors, sid)] = Resource(Class.sensors, sid, {"name": f"s{sid}", "type": stype,
                                                                  "uniqueid": f"u{sid}", "state": {}})
    for sid, body in (schedules or {}).items():
        res[(Class.schedules, sid)] = Resource(Class.schedules, sid, {"name": f"t{sid}", **body})
    return type(v)(v.bridge_id, res, v.capabilities, v.our_key_tokens, v.receipts, v.localtime)


def _reason(a: Automation, v: Any) -> Reason | None:
    try:
        compile_automation(a, v)
    except CompileError as e:
        return e.reason
    return None


@pytest.mark.parametrize("trig", [Presence("@n"), Dark("@n"), Button("@n", 1)])
def test_physical_trigger_on_a_virtual_is_unsupported(trig: Any) -> None:
    a = Automation("p", "p", (Behavior(trig, (SetGroup("82", on=True),)),), virtuals=(Virtual("n"),))
    assert _reason(a, _sview({})) is Reason.UNSUPPORTED


def test_trigger_field_must_match_the_sensor_type() -> None:
    v = _sview({"5": "ZLLPresence", "6": "ZLLLightLevel", "7": "ZLLSwitch"})
    def one(t: Any, rs: Any = ()) -> Reason | None:
        return _reason(Automation("t", "t", (Behavior(t, (SetGroup("82", on=True),), rs),)), v)
    assert one(Presence("6")) is Reason.UNSUPPORTED  # presence only on a presence sensor
    assert one(Dark("5")) is Reason.UNSUPPORTED  # dark only on a light sensor
    assert one(Button("6", 1)) is Reason.UNSUPPORTED  # buttonevent only on a switch
    assert one(Button("7", 1), (DarkIs("7", True),)) is Reason.UNSUPPORTED  # restrictions too
    assert one(Presence("5")) is None and one(Dark("6")) is None and one(Button("7", 1), (DarkIs("6", True),)) is None


def test_raw_write_must_match_the_virtual_type() -> None:
    v = _sview({"1": "ZLLSwitch"})
    a = Automation("r", "r", (Behavior(Button("1", 1), (Raw("/sensors/@n/state", {"flag": True}),)),),
                   virtuals=(Virtual("n"),))
    assert _reason(a, v) is Reason.UNSUPPORTED
    ok = Automation("r", "r", (Behavior(Button("1", 1), (Raw("/sensors/@n/state", {"status": 2}),)),),
                    virtuals=(Virtual("n"),))
    assert _reason(ok, v) is None


def _hop(schedule: dict[str, Any], body: dict[str, Any] | None = None) -> tuple[Automation, Any]:
    """Ours: room off -> on. A foreign rule: room on -> arm schedule 5. Schedule 5's command decides."""
    f = {"conditions": [{"address": "/groups/82/state/any_on", "operator": "eq", "value": "true"},
                        {"address": "/groups/82/state/any_on", "operator": "dx"}],
         "actions": [{"address": "/schedules/5", "method": "PUT", "body": body or {"status": "enabled"}}]}
    v = _sview({}, {"900": f}, {"5": schedule})
    return Automation("h", "h", (Behavior(GroupPower("82", on=False), (SetGroup("82", on=True),)),)), v


def test_cycle_through_a_schedule_hop_is_refused() -> None:
    a, v = _hop({"command": {"address": "/api/x/groups/82/action", "method": "PUT", "body": {"on": False}},
                 "localtime": "PT00:05:00", "status": "disabled"})
    assert _reason(a, v) is Reason.CYCLE
    a, v = _hop({"command": {"address": "/api/x/groups/82/action", "method": "PUT", "body": {"on": False}}},
                {"status": "disabled"})
    assert _reason(a, v) is None, "a disarm fires nothing"
    a, v = _hop({"command": {"address": "/api/x/lights/9/state", "method": "PUT", "body": {"on": True}}})
    assert _reason(a, v) is None, "the timer writes something ours never reads"


def test_unreadable_schedule_command_is_cycle_unknown() -> None:
    a, v = _hop({"localtime": "PT00:05:00"})  # no command
    assert _reason(a, v) is Reason.CYCLE_UNKNOWN


def test_concrete_id_cycle_is_refused_at_install(r: R) -> None:
    """Foreign rules already reference the sensor id the bridge will hand our memory sensor next;
    only the concrete ids close the loop."""
    nxt = str(max(int(x) for x in r.rb.dump["sensors"]) + 2)  # +1 is the stand-in switch below
    sw = _sw(r)
    assert int(sw) + 1 == int(nxt)
    for rid, (want, on) in (("900", ("1", False)), ("901", ("0", True))):
        r.rb.dump["rules"][rid] = {
            "name": f"f{rid}", "owner": "key:other", "status": "disabled", "recycle": False, "created": "x",
            "conditions": [{"address": f"/sensors/{nxt}/state/status", "operator": "eq", "value": want},
                           {"address": f"/sensors/{nxt}/state/lastupdated", "operator": "dx"}],
            "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": on}}]}
    src = Automation("cc", "cc", (Behavior(GroupPower("82", on=True), (SetVirtual("@m", 1),)),
                                  Behavior(GroupPower("82", on=False), (SetVirtual("@m", 0),))),
                     virtuals=(Virtual("m"),))
    plan = _plan(r, src)  # symbolic: no loop, so compile accepts
    rules_before = sorted(r.rb.dump["rules"])
    foreign_before = {rid: dict(r.rb.dump["rules"][rid]) for rid in ("900", "901")}
    with pytest.raises(CompileError) as e:
        r.be.install(plan)
    # an id foreign rules already name is POISONED. The refusal comes at the
    # same gate as the concrete-id cycle check (before the first rule POST) and is broader: any foreign reference,
    # not only one that closes a loop. The concrete cycle check is gated by its own test (a loop through OUR
    # earlier install, tests/web/test_poisoned_referrer_journal.py), where poison does not apply.
    assert e.value.reason is Reason.ID_POISONED and "rules/900" in e.value.detail and "rules/901" in e.value.detail, \
        e.value
    assert sorted(r.rb.dump["rules"]) == rules_before, "a rule was created"
    rec = next(x for x in (r.w.store.get(i) for i, _, _ in r.w.store.all_rows()) if x and x.automation_id == "auto:cc")
    assert _sensor_ids(rec) == [nxt]
    # those rules named the id BEFORE we were handed it, so the reap deletes it at once (the Middle sensors/48 case
    # left it marked, inert and undeletable); the foreign rules are never written
    assert nxt not in r.rb.dump["sensors"]
    assert rec.source_snapshot.get("cleanup_pending") is False
    assert {rid: r.rb.dump["rules"][rid] for rid in ("900", "901")} == foreign_before
    assert not any(k == "install_cleanup_failed" for k, _, _ in r.alerts)


def test_uninstall_refuses_a_cross_automation_dependency(r: R) -> None:
    sw = _sw(r)
    a = r.be.install(_plan(r, Automation("ga", "ga", (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),),
                                         gated=True)))
    gate = _sensor_ids(a)[0]
    b = r.be.install(_plan(r, Automation("gb", "gb", (Behavior(Button(sw, 2), (RunAutomation(gate, False),)),))))
    n = len(r.rb.writes)
    with pytest.raises(WriteRefused) as e:
        r.be.uninstall(a)
    assert e.value.code is Code.DEPENDENCY and f"rules/{_rule_ids(b)[0]}" in e.value.detail, e.value
    assert len(r.rb.writes) == n and gate in r.rb.dump["sensors"]
    r.be.uninstall(b)
    r.be.uninstall(a)
    assert r.ours_on_bridge() == []


def test_writer_delete_refuses_an_ours_referrer_outside_the_plan(r: R) -> None:
    sw = _sw(r)
    a = r.be.install(_plan(r, Automation("ga", "ga", (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),),
                                         gated=True)))
    gate = _sensor_ids(a)[0]
    r.be.install(_plan(r, Automation("gb", "gb", (Behavior(Button(sw, 2), (RunAutomation(gate, False),)),))))
    with pytest.raises(WriteRefused) as e:
        r.w.revert(a.receipt_id, principal="ace")
    assert e.value.code is Code.DEPENDENCY


# ======================================================================== strict execute and drift
def test_execute_stops_at_the_first_unverified_op(r: R) -> None:
    """Uninstall: DELETE /rules/N is acked but the rule is still there. The memory sensor it writes
    must NOT be deleted after it (a live rule pointing at a free, reusable id)."""
    rec = r.be.install(_plan(r, _mem(_sw(r), "a")))
    rid, sid = _rule_ids(rec)[0], _sensor_ids(rec)[0]
    sess = r.w._session
    real = sess.send

    def send(method: str, path: str, body: Any = None) -> Any:
        if method == "DELETE" and path == f"/rules/{rid}":
            keep = dict(r.rb.dump["rules"][rid])
            out = real(method, path, body)
            r.rb.dump["rules"][rid] = keep
            return out
        return real(method, path, body)
    sess.send = send  # type: ignore[method-assign]
    with pytest.raises(WriteUnverified) as e:
        r.be.uninstall(rec)
    assert "not sent" in str(e.value)
    assert sid in r.rb.dump["sensors"], "the sensor was deleted after its rule's delete did not verify"


def test_cross_install_target_reused_is_drift(r: R) -> None:
    sw = _sw(r)
    a = r.be.install(_plan(r, Automation("ga", "ga", (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),),
                                         gated=True)))
    gate = _sensor_ids(a)[0]
    b = r.be.install(_plan(r, Automation("gb", "gb", (Behavior(Button(sw, 2), (RunAutomation(gate, False),)),))))
    assert b.source_snapshot.get("ref_tags") == {f"/sensors/{gate}": recorded_tag(
        next(o for o in a.ops if o.addr.id == gate and o.addr.cls is Class.sensors))}
    r.rb.dump["sensors"].pop(gate)  # someone deletes A's gate
    c = r.be.install(_plan(r, Automation("gc", "gc", (Behavior(Button(sw, 3), (SetGroup("82", on=True),)),),
                                         gated=True)))
    assert gate in _sensor_ids(c), "the id must be reused for this to mean anything"
    drifts = [d for d in r.be.check_drift(DEV_BRIDGE) if d.receipt_id == b.receipt_id]
    assert len(drifts) == 1 and drifts[0].disabled and f"/sensors/{gate}" in drifts[0].detail, drifts


def test_memory_sensor_replaced_before_the_rule_post_aborts(r: R) -> None:
    sess = r.w._session
    real = sess.send
    box: dict[str, Any] = {}

    def send(method: str, path: str, body: Any = None) -> Any:
        out = real(method, path, body)
        if method == "POST" and path == "/sensors" and "sid" not in box:
            sid = str(out[0]["success"]["id"])
            box["sid"] = sid
            r.rb.dump["sensors"][sid]["name"] = "someone else ha:AAAAAA"  # replaced after its readback
        return out
    plan = _plan(r, _mem(_sw(r), "a"))
    sess.send = send  # type: ignore[method-assign]
    n_rules = len(r.rb.dump["rules"])
    # the create's own readback no longer shows what was POSTed -> lost_race, the plan
    # stops there (strict), before any rule is sent
    with pytest.raises(WriteUnverified) as e:
        r.be.install(plan)
    assert [o.outcome for o in e.value.receipt.ops] == [OpOutcome.lost_race]  # type: ignore[attr-defined]
    assert len(r.rb.dump["rules"]) == n_rules, "a rule targeting the replaced sensor was posted"
    assert box["sid"] in r.rb.dump["sensors"], "the replacement (not ours) was deleted"


def test_unverified_op_closes_the_receipt_with_cleanup_pending(r: R) -> None:
    """create memory sensor -> modify it (another client wins the readback: lost_race) -> create a
    rule. The plan stops at the modify; its CLOSING record carries cleanup_pending; no rule is sent."""
    sess = r.w._session
    real = sess.send

    def send(method: str, path: str, body: Any = None) -> Any:
        out = real(method, path, body)
        if method == "PUT" and path.startswith("/sensors/") and path.endswith("/state"):
            r.rb.dump["sensors"][path.split("/")[2]]["state"]["status"] = 5
        return out
    sess.send = send  # type: ignore[method-assign]
    plan = _plan(r, _mem(_sw(r), "a"))
    from dataclasses import replace
    from hue_bridge_ui.backend.hue_v1_rules import to_writer_plan
    wp = to_writer_plan(plan)
    sens = next(o for o in wp.ops if o.addr.cls is Class.sensors)
    rules = [o for o in wp.ops if o.addr.cls is Class.rules]
    wp = replace(wp, cleanup_on_failure=True, ops=(sens, Op(OpKind.modify, Address(Class.sensors, sens.addr.id,
                                                                                    ("state",)), {"status": 1}, expect_tag=None),
                                                   *rules))
    n_posts = sum(1 for m, p, _, _ in r.rb.writes if m == "POST" and p == "/rules")
    with pytest.raises(WriteUnverified) as e:
        r.w.execute(wp, principal="ace")
    rec = r.w.store.get(e.value.receipt_id)
    assert rec is not None and rec.source_snapshot.get("cleanup_pending") is True, rec
    assert [o.outcome for o in rec.ops] == [OpOutcome.ok, OpOutcome.lost_race]
    assert sum(1 for m, p, _, _ in r.rb.writes if m == "POST" and p == "/rules") == n_posts, "a rule was sent"


def test_legacy_shared_tag_resolves_by_address() -> None:
    t = make_tag()  # one tag on both creates: an older version's receipt shape
    ops = tuple(ReceiptOp(Address(Class.sensors, i), OpKind.create, None, {"name": f"m {t}"}, OpOutcome.ok)
                for i in ("50", "51"))
    rec = Receipt("rc_old", DEV_BRIDGE, "auto:x", "t", "ace", ops, {})
    op = creating_op(Resource(Class.sensors, "51", {"name": f"m {t}"}), rec)
    assert op is not None and op.addr.id == "51"


def test_uninstall_names_a_foreign_referrer_as_dependency(r: R) -> None:  # backend-level
    """The backend refuses BEFORE the writer: a foreign rule on our memory sensor is a DEPENDENCY
    naming the referrer (the writer alone would say OWNERSHIP reverse_ref)."""
    rec = r.be.install(_plan(r, _mem(_sw(r), "a")))
    sid = _sensor_ids(rec)[0]
    r.rb.dump["rules"]["9999"] = {"name": "foreign on ours", "owner": "key:other", "status": "enabled",
                                  "recycle": False, "created": "x",
                                  "conditions": [{"address": f"/sensors/{sid}/state/status", "operator": "eq",
                                                  "value": "1"}],
                                  "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": False}}]}
    n = len(r.rb.writes)
    with pytest.raises(WriteRefused) as e:
        r.be.uninstall(rec)
    assert e.value.code is Code.DEPENDENCY and "rules/9999" in e.value.detail, e.value
    assert len(r.rb.writes) == n
    del r.rb.dump["rules"]["9999"]
    r.be.uninstall(rec)


def test_stale_reap_never_deletes_a_replacement(r: R, monkeypatch: pytest.MonkeyPatch) -> None:
    """The reap decides `todo` from one read; before its DELETE the id is handed to another create.
    The delete carries the original tag, so the writer refuses it."""
    # the rule POST is refused and so is the rollback's sensor DELETE: the sensor stays outstanding
    r.rb.reject_next = lambda m, p, b: [{"error": {"type": 901, "address": p, "description": "f"}}] \
        if (m == "POST" and p == "/rules") or (m == "DELETE" and p.startswith("/sensors/")) else None
    with pytest.raises(WriteFailed):
        r.be.install(_plan(r, _mem(_sw(r), "a")))
    r.rb.reject_next = None
    rec = next(x for x in (r.w.store.get(i) for i, _, _ in r.w.store.all_rows()) if x and x.automation_id == "auto:a")
    sid = _sensor_ids(rec)[0]
    assert sid in r.rb.dump["sensors"] and rec.source_snapshot.get("cleanup_pending") is True
    # the swap lands AFTER the writer validated the delete (inside its pre-image read): only the
    # write-time identity re-check, driven by the backend's expect_tag, can refuse it
    real = r.w._pre_image

    def pre_image(addr: Address) -> Any:
        if addr == Address(Class.sensors, sid):
            r.rb.dump["sensors"][sid]["name"] = "another install ha:" + "BBBBBB"
        return real(addr)
    monkeypatch.setattr(r.w, "_pre_image", pre_image)
    r.be.reap_partial(DEV_BRIDGE)
    assert sid in r.rb.dump["sensors"], "a stale reap deleted the resource now at that id"
