"""Receipt state, cleanup and effects: one reproducing test per mechanism, each RED before its fix.

  1  one receipt-state transition
  2  cleanup respects dependencies
  3  effects + verdicts read reality
"""

from __future__ import annotations

from typing import Any

import pytest

from hue_bridge_ui.backend.hue_v1_rules import compiler as comp
from hue_bridge_ui.core.address import Class
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, RecordKind
from hue_bridge_ui.core.volatility import light_fields
from hue_bridge_ui.model.automation import Automation, Behavior, Button, GroupPower, SetGroup, SetVirtual, Virtual
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteFailed
from hue_bridge_ui.writer.journal import Journal, ReceiptStore
from tests.compiler.test_install import R, _plan, _sw, r  # noqa: F401  (r is the fixture)
from tests.compiler.test_model_detached_json import _refuses_cycle, _view
from tests.compiler.test_credentials_and_journal import _drop_response, _one_rule


# ======================================================================== 1  receipt state
def test_delete_then_annotate_leaves_created_empty(r: R) -> None:
    rec = r.be.install(_plan(r, _one_rule(_sw(r))))
    assert r.w.store.created_rows(), "the install projected its create"
    r.be.uninstall(rec)
    assert r.w.store.created_rows() == []
    after = r.w.annotate(rec.receipt_id, {"note": 1})
    assert after.source_snapshot.get("note") == 1
    last = list(Journal(r.tmp / "j" / "j.jsonl").records())[-1]
    assert last.kind is RecordKind.annotation and set(last.payload) == {"receipt_id", "updates"}, last
    assert r.w.store.created_rows() == [], "annotate brought a deleted create back"
    # and a full replay of the journal agrees
    fresh = ReceiptStore(r.tmp / "replay.db")
    j = Journal(r.tmp / "j" / "j.jsonl")
    fresh.roll_forward(j)
    assert fresh.created_rows() == [] and fresh.all_rows() == r.w.store.all_rows()
    j.close()
    fresh.close()


def test_annotate_never_steals_a_reused_id(r: R) -> None:
    a = r.be.install(_plan(r, _one_rule(_sw(r), "a")))
    rid = next(o.addr.id for o in a.ops if o.addr.cls is Class.rules)
    r.be.uninstall(a)
    b = r.be.install(_plan(r, _one_rule(_sw(r), "b")))
    rid_b = next(o.addr.id for o in b.ops if o.addr.cls is Class.rules)
    r.w.annotate(a.receipt_id, {"cleanup_pending": False})
    owner = r.w.store.lookup(DEV_BRIDGE, Class.rules, rid_b)
    assert owner is not None and owner.receipt_id == b.receipt_id, (rid, rid_b, owner)


def test_rejournal_never_reprojects_a_deleted_create(tmp_path: Any) -> None:  # resolve_unknown path
    """A receipt re-journaled under its own id (resolve_unknown claiming a late create) projects only
    the create that BECAME ok; one already ok and deleted since stays deleted."""
    from hue_bridge_ui.core.address import Address
    from hue_bridge_ui.core.receipts import Receipt, ReceiptOp, next_record
    from hue_bridge_ui.writer.journal import receipt_to_json
    s = ReceiptStore(tmp_path / "s.db")
    a1, a2 = Address(Class.sensors, "50"), Address(Class.rules, "128")
    first = Receipt("rc_a", DEV_BRIDGE, "auto:x", "t0", "ace",
                    (ReceiptOp(a1, OpKind.create, None, {"name": "m"}, OpOutcome.ok),
                     ReceiptOp(Address(Class.rules, "$ref:r0"), OpKind.create, None, None, OpOutcome.unknown)), {})
    gone = Receipt("rc_d", DEV_BRIDGE, "reap:auto:x", "t1", "ace", (ReceiptOp(a1, OpKind.delete, {"name": "m"}, None,
                                                                                OpOutcome.ok),), {})
    resolved = Receipt("rc_a", DEV_BRIDGE, "auto:x", "t0", "ace",
                       (first.ops[0], ReceiptOp(a2, OpKind.create, None, {"name": "r"}, OpOutcome.ok)), {})
    prev = None
    for rec in (first, gone, resolved):
        prev = next_record(prev, RecordKind.write_log, {"receipt": receipt_to_json(rec)})
        s.apply(prev)
    assert [(c, i, rid) for _, c, i, rid in s.created_rows()] == [("rules", "128", "rc_a")]
    s.close()


class _Killed(BaseException):
    """Stands in for SIGKILL: nothing after it runs, and no handler catches it."""


def test_kill_between_finish_and_handler_leaves_cleanup_pending(r: R) -> None:
    plan = _plan(r, Automation("k", "k", (Behavior(Button(_sw(r), 1), (SetVirtual("@m", 1),)),),
                               virtuals=(Virtual("m"),)))
    r.rb.reject_next = lambda m, p, b: [{"error": {"type": 301, "address": p, "description": "full"}}] \
        if m == "POST" and p == "/rules" else None
    orig = r.w._log

    def log(kind: RecordKind, payload: Any) -> None:
        orig(kind, payload)
        if kind is RecordKind.write_log:
            raise _Killed()  # the failed receipt is closed; the install handler never runs
    r.w._log = log  # type: ignore[method-assign]
    with pytest.raises(_Killed):
        r.be.install(plan)
    r.rb.reject_next = None
    assert r.ours_on_bridge(), "the memory sensor landed before the rule POST was refused"
    r.reopen()
    recs = [x for x in (r.w.store.get(i) for i, _, _ in r.w.store.all_rows()) if x and x.automation_id == "auto:k"]
    assert len(recs) == 1 and recs[0].source_snapshot.get("cleanup_pending") is True, recs
    assert r.be.reap_partial(DEV_BRIDGE) == [recs[0].receipt_id]
    assert r.ours_on_bridge() == []


def test_marker_is_in_the_closing_record_not_a_later_one(r: R, monkeypatch: pytest.MonkeyPatch) -> None:
    _drop_response(r, monkeypatch, hide=False)
    r.rb.reject_next = lambda m, p, b: [{"error": {"type": 901, "address": p, "description": "x"}}] \
        if m == "DELETE" else None
    with pytest.raises(WriteFailed) as e:
        r.be.install(_plan(r, _one_rule(_sw(r))))
    r.rb.reject_next = None
    closing = [x for x in Journal(r.tmp / "j" / "j.jsonl").records() if x.kind is RecordKind.write_log
               and x.payload["receipt"]["receipt_id"] == e.value.receipt_id]
    assert closing and closing[0].payload["receipt"]["source_snapshot"].get("cleanup_pending") is True


# ======================================================================== 2  dependencies
def test_unknown_rule_create_keeps_its_memory_sensors(r: R, monkeypatch: pytest.MonkeyPatch) -> None:
    src = Automation("dep", "dep", (Behavior(Button(_sw(r), 1), (SetVirtual("@m", 1),)),), virtuals=(Virtual("m"),))
    box = _drop_response(r, monkeypatch, hide=True)
    with pytest.raises(WriteFailed) as e:
        r.be.install(_plan(r, src))
    rec = r.w.store.get(e.value.receipt_id)
    assert rec is not None
    mem = [o.addr.id for o in rec.ops if o.kind is OpKind.create and o.addr.cls is Class.sensors]
    assert [o.outcome for o in rec.ops if o.addr.cls is Class.rules] == [OpOutcome.unknown]
    assert mem and all(m in r.rb.dump["sensors"] for m in mem), "a sensor the unresolved rule names was deleted"
    assert rec.source_snapshot.get("cleanup_pending") is True
    assert r.be.reap_partial(DEV_BRIDGE) == [], "still unresolved: nothing to finish"
    assert all(m in r.rb.dump["sensors"] for m in mem)
    box["restore"]()  # the delayed rule POST lands
    n = len(r.rb.writes)
    assert r.be.reap_partial(DEV_BRIDGE) == [e.value.receipt_id]
    deletes = [p for m, p, _, _ in r.rb.writes[n:] if m == "DELETE"]
    assert [p.split("/")[1] for p in deletes] == ["rules", *["sensors"] * len(mem)], deletes
    assert r.ours_on_bridge() == []


# ======================================================================== 3  effects + verdicts
_COLOUR_KEYS = ("ct", "ct_inc", "xy", "xy_inc", "hue", "hue_inc", "sat", "sat_inc", "effect", "colormode")


@pytest.mark.parametrize("cls,sub", [(Class.lights, ("state",)), (Class.groups, ("action",))])
def test_every_light_field_a_write_yields_is_in_the_table(cls: Class, sub: tuple[str, ...]) -> None:
    produced = comp.produced_fields()
    colour = {f for f in light_fields({"ct": 0})}
    for k in comp.EFFECT_TABLE[(cls, sub)]:
        want = set(light_fields({k: 0})) | (colour if k in _COLOUR_KEYS else set())
        got = {f"{s[0]}.{f}" for c, s, f in produced[(cls, sub, k)] if c is Class.lights}
        assert want <= got, (cls, k, sorted(want - got))


def test_ct_write_reaches_a_rule_on_xy() -> None:
    f = {"conditions": [{"address": "/lights/8/state/xy", "operator": "dx"}],
         "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": False}}]}
    v = _view({"82": ["8"]}, ["8"], {"900": f})
    a = Automation("t", "t", (Behavior(GroupPower("82", on=False), (SetGroup("82", on=True, ct=300),)),))
    assert _refuses_cycle(a, v)


def test_lost_race_disable_is_reported_disable_failed(r: R, monkeypatch: pytest.MonkeyPatch) -> None:
    rec = r.be.install(_plan(r, _one_rule(_sw(r))))
    rid = next(o.addr.id for o in rec.ops if o.addr.cls is Class.rules)
    rule = r.rb.dump["rules"][rid]
    rule["actions"] = [{"address": "/groups/0/action", "method": "PUT", "body": {"on": False}}]  # someone else
    sess = r.w._session
    real = sess.send

    def send(method: str, path: str, body: Any = None) -> Any:
        out = real(method, path, body)
        if method == "PUT" and path == f"/rules/{rid}" and body == {"status": "disabled"}:
            rule["status"] = "enabled"  # another client re-enables it before our readback
        return out
    monkeypatch.setattr(sess, "send", send)
    drifts = r.be.check_drift(DEV_BRIDGE)
    assert len(drifts) == 1 and not drifts[0].disabled, drifts
    assert "disable_failed" in drifts[0].detail
    assert any(k == "disable_failed" for k, _, _ in r.alerts), r.alerts
    assert any(k == "target_drift" and "NOT disabled" in d for k, _, d in r.alerts), r.alerts
