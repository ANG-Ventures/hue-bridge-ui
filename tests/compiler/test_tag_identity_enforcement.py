"""ENFORCEMENT for the two identity classes.

  A  tag identity    inverse modifies carry expect_tag, identity before EVERY dependent rule POST, ref tags
                     from the COMPILE view, re-journal dedup by (receipt_id, op index).
                     Enforcement: `Op.expect_tag` is REQUIRED on modify/delete (raises at construction)
                     + a static test over every `Op(` site in hue_bridge_ui/.
  B  verification    creates readback-verified, else lost_race; a lost_race create is still cleaned up.
                     Enforcement: ONE `verify(kind, ...)` for every OpKind + a test iterating OpKind,
                     and a static test that the writer's outcome decisions all go through it.
"""

from __future__ import annotations

import ast
import inspect
from typing import Any

import pytest

from hue_bridge_ui.backend import CompileError, Reason
from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.receipts import (
    OpKind, OpOutcome, Receipt, ReceiptOp, RecordKind, landed_create, next_record,
)
from hue_bridge_ui.core.tag import tag_for, tag_of
from hue_bridge_ui.model.automation import Automation, Behavior, Button, RunAutomation, SetGroup
from hue_bridge_ui.writer import writer as wm
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteRefused, WriteUnverified
from hue_bridge_ui.writer.journal import ReceiptStore, receipt_to_json
from hue_bridge_ui.writer.writer import Op, Plan, verify
from tests._fixtures import REPO
from tests.compiler.test_install import R, _cycle, _plan, _sw, r  # noqa: F401  (r is the fixture)
from tests.compiler.test_identity_by_creation_tag import _mem, _rule_ids, _sensor_ids


# ======================================================================== A  enforcement
@pytest.mark.parametrize("kind", [OpKind.modify, OpKind.delete])
def test_op_without_expect_tag_raises(kind: OpKind) -> None:
    with pytest.raises(TypeError, match="expect_tag is required"):
        Op(kind, Address(Class.rules, "5"), {"status": "disabled"} if kind is OpKind.modify else None)
    Op(kind, Address(Class.rules, "5"), {"status": "disabled"} if kind is OpKind.modify else None, expect_tag=None)


def test_create_takes_no_expect_tag() -> None:
    assert Op(OpKind.create, Address(Class.sensors, "$ref:m"), {}).expect_tag is None
    with pytest.raises(ValueError):
        Op(OpKind.create, Address(Class.sensors, "$ref:m"), {}, expect_tag=tag_for("rc_x", 0))


def _op_sites_without_expect_tag() -> list[str]:
    """Every `Op(` construction in hue_bridge_ui/ that is not a literal `OpKind.create` and passes no
    `expect_tag=` keyword. A kind that is not a literal counts as a modify/delete."""
    out: list[str] = []
    for p in sorted((REPO / "hue_bridge_ui").rglob("*.py")):
        tree = ast.parse(p.read_text(encoding="utf-8"))
        for n in ast.walk(tree):
            if not (isinstance(n, ast.Call) and isinstance(n.func, ast.Name) and n.func.id == "Op"):
                continue
            k = n.args[0] if n.args else next((kw.value for kw in n.keywords if kw.arg == "kind"), None)
            if isinstance(k, ast.Attribute) and k.attr == "create":
                continue
            if not any(kw.arg == "expect_tag" for kw in n.keywords):
                out.append(f"{p.relative_to(REPO)}:{n.lineno}")
    return out


def test_every_op_site_in_hue_bridge_ui_passes_expect_tag() -> None:
    sites = _op_sites_without_expect_tag()
    assert sites == [], f"Op(...) modify/delete without expect_tag: {sites}"
    # and the scan sees real sites (known-positive control: a broken scan finds nothing)
    n = sum(1 for p in (REPO / "hue_bridge_ui").rglob("*.py") for x in ast.walk(ast.parse(p.read_text()))
            if isinstance(x, ast.Call) and isinstance(x.func, ast.Name) and x.func.id == "Op")
    assert n >= 10, n


def test_inverse_modify_carries_the_tag_and_a_reused_scene_id_refuses_the_revert(r: R) -> None:
    from hue_bridge_ui.control import DirectControl
    dc = DirectControl({DEV_BRIDGE: r.w}, principal="ace")
    sid = dc.create_scene(DEV_BRIDGE, "s", ["8"]).ops[0].addr.id
    tag = tag_of(Resource(Class.scenes, sid, r.rb.dump["scenes"][sid]))
    ed = dc.edit_scene(DEV_BRIDGE, sid, name="renamed")
    inv = r.w.inverse(ed)
    assert [o.expect_tag for o in inv.ops] == [tag], inv.ops
    # the scene's identity changes under the same id (someone else's scene now): revert is refused
    r.rb.dump["scenes"][sid]["appdata"] = {"version": 1, "data": tag_for("rc_other", 0)}
    with pytest.raises(WriteRefused) as e:
        r.w.revert(ed.receipt_id, principal="ace", force=True, confirm=f"force {ed.receipt_id}")
    assert e.value.reason == "identity_mismatch", e.value


def test_identity_is_rechecked_before_every_dependent_rule_post(r: R) -> None:
    """Three rules read the cycle sensor. It is replaced AFTER the first rule POST: the second rule
    must not be posted (r5 checked only before the first)."""
    plan = _plan(r, _cycle(_sw(r)))
    sess = r.w._session
    real = sess.send
    box: dict[str, Any] = {"rules": 0}

    def send(method: str, path: str, body: Any = None) -> Any:
        out = real(method, path, body)
        if method == "POST" and path == "/sensors":
            box.setdefault("sids", []).append(str(out[0]["success"]["id"]))
        if method == "POST" and path == "/rules":
            box["rules"] += 1
            if box["rules"] == 1:
                for sid in box["sids"]:
                    r.rb.dump["sensors"][sid]["name"] = "someone else " + tag_for("rc_other", 0)
        return out
    sess.send = send  # type: ignore[method-assign]
    with pytest.raises(CompileError) as e:
        r.be.install(plan)
    sess.send = real  # type: ignore[method-assign]
    assert e.value.reason is Reason.MISSING, e.value
    assert box["rules"] == 1, f"{box['rules']} rule POSTs after the sensor was replaced"


def test_ref_tags_come_from_the_compile_view_not_install(r: R) -> None:
    sw = _sw(r)
    a = r.be.install(_plan(r, Automation("ga", "ga", (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),),
                                         gated=True)))
    gate = _sensor_ids(a)[0]
    plan_b = _plan(r, Automation("gb", "gb", (Behavior(Button(sw, 2), (RunAutomation(gate, False),)),)))
    want = tag_of(Resource(Class.sensors, gate, r.rb.dump["sensors"][gate]))
    assert plan_b.source_snapshot["ref_tags"] == {f"/sensors/{gate}": want}  # captured at compile
    # between compile and install the gate is deleted and its id handed to another install
    r.rb.dump["sensors"].pop(gate)
    c = r.be.install(_plan(r, Automation("gc", "gc", (Behavior(Button(sw, 3), (SetGroup("82", on=True),)),),
                                         gated=True)))
    assert gate in _sensor_ids(c), "the id must be reused for this to mean anything"
    n_rules = len(r.rb.dump["rules"])
    with pytest.raises(CompileError) as e:
        r.be.install(plan_b)  # the stale plan: never re-captured against the install-time view
    assert e.value.reason is Reason.MISSING and f"/sensors/{gate}" in e.value.detail, e.value
    assert len(r.rb.dump["rules"]) == n_rules


def test_rejournal_dedup_is_by_op_index_not_address(tmp_path: Any) -> None:
    """op0 created /sensors/50, op1 deleted it, op2 was unknown and resolves to the reused /sensors/50.
    Re-journaling must project op2 (a different op), whatever the address."""
    s = ReceiptStore(tmp_path / "s.db")
    a50 = Address(Class.sensors, "50")
    t0, t2 = tag_for("rc_r", 0), tag_for("rc_r", 2)
    ops0 = (ReceiptOp(a50, OpKind.create, None, {"name": "m " + t0}, OpOutcome.ok, None, t0),
            ReceiptOp(a50, OpKind.delete, {"name": "m " + t0}, None, OpOutcome.ok),
            ReceiptOp(Address(Class.sensors, "$ref:m2"), OpKind.create, None, None, OpOutcome.unknown, None, t2))
    first = Receipt("rc_r", DEV_BRIDGE, "auto:r", "t0", "ace", ops0, {})
    resolved = Receipt("rc_r", DEV_BRIDGE, "auto:r", "t0", "ace",
                       (*ops0[:2], ReceiptOp(a50, OpKind.create, None, {"name": "m2 " + t2}, OpOutcome.ok, None, t2)),
                       {})
    prev = None
    for rec in (first, resolved):
        prev = next_record(prev, RecordKind.write_log, {"receipt": receipt_to_json(rec)})
        s.apply(prev)
    rows = {(cls, i): rid for _, cls, i, rid in s.created_rows()}
    assert rows == {("sensors", "50"): "rc_r"}, rows
    s.close()


# ======================================================================== B  enforcement
_T = tag_for("rc_x", 0)
_GOOD: dict[OpKind, tuple[Any, Any]] = {
    OpKind.create: ({"name": "m " + _T, "state": {"status": 0}},
                    {"name": "m " + _T, "state": {"status": 0, "lastupdated": "none"}, "type": "x"}),
    OpKind.modify: ({"name": "n"}, {"name": "n", "type": "x"}),
    OpKind.delete: (None, None),
    # adopt/release: the resource still exists and shows the status the op wrote
    OpKind.adopt: ({"status": "disabled"}, {"name": "r", "status": "disabled"}),
    OpKind.release: ({"status": "enabled"}, {"name": "r", "status": "enabled"}),
}
_BAD: dict[OpKind, tuple[Any, Any]] = {
    OpKind.create: ({"name": "m " + _T, "state": {"status": 0}}, {"name": "m " + _T, "state": {"status": 4}}),
    OpKind.modify: ({"name": "n"}, {"name": "other"}),
    OpKind.delete: (None, {"name": "still here"}),
    OpKind.adopt: ({"status": "disabled"}, {"name": "r", "status": "enabled"}),
    OpKind.release: ({"status": "enabled"}, None),
}


@pytest.mark.parametrize("kind", list(OpKind))
def test_verify_has_a_branch_for_every_op_kind(kind: OpKind) -> None:
    """Iterates OpKind: a kind with no verify branch fails here (match falls to assert_never), and each
    branch must tell a matching readback from a diverged one."""
    assert kind in _GOOD and kind in _BAD, f"no verify fixture for {kind}"
    addr = Address(Class.sensors, "5")
    assert verify(kind, addr, *_GOOD[kind]) == [], kind
    assert verify(kind, addr, *_BAD[kind]) != [], kind


def test_create_missing_on_readback_does_not_verify() -> None:
    assert verify(OpKind.create, Address(Class.rules, "5"), {"name": "x"}, None) == ["<resource>"]


def test_writer_decides_every_outcome_through_verify() -> None:
    """Static: the only readback comparison the writer's write paths call is `verify`."""
    src = inspect.getsource(wm)
    tree = ast.parse(src)
    cls = next(n for n in tree.body if isinstance(n, ast.ClassDef) and n.name == "BridgeWriter")
    called = {n.func.id for n in ast.walk(cls) if isinstance(n, ast.Call) and isinstance(n.func, ast.Name)}
    assert "verify" in called
    assert not called & {"intent_mismatch", "readback_mismatch", "_subset_mismatch", "light_state_mismatch"}, called


def test_create_whose_readback_differs_is_lost_race(r: R) -> None:
    sess = r.w._session
    real = sess.send

    def send(method: str, path: str, body: Any = None) -> Any:
        out = real(method, path, body)
        if method == "POST" and path == "/sensors":
            r.rb.dump["sensors"][str(out[0]["success"]["id"])]["state"]["status"] = 9  # someone else, pre-readback
        return out
    sess.send = send  # type: ignore[method-assign]
    body = {"name": "m", "type": "CLIPGenericStatus", "modelid": "HUE_BRIDGE_UI", "swversion": "1", "uniqueid": "hue-bridge-ui-r6",
            "manufacturername": "hue_bridge_ui", "state": {"status": 0}}
    with pytest.raises(WriteUnverified) as e:
        r.w.execute(Plan(DEV_BRIDGE, "x", (Op(OpKind.create, Address(Class.sensors, "$ref:m"), body),)),
                    principal="ace")
    sess.send = real  # type: ignore[method-assign]
    ops = e.value.receipt.ops  # type: ignore[attr-defined]
    assert [o.outcome for o in ops] == [OpOutcome.lost_race]
    assert landed_create(ops[0]) and ops[0].tag is not None


def test_lost_race_rule_create_is_cleaned_up_not_hidden(r: R) -> None:
    """A rule-only install whose rule readback differs: the install fails, and its rule (which exists,
    with its tag) is deleted by the cleanup; nothing tagged is left, inspect hides nothing live."""
    sess = r.w._session
    real = sess.send

    def send(method: str, path: str, body: Any = None) -> Any:
        out = real(method, path, body)
        if method == "POST" and path == "/rules":
            rid = str(out[0]["success"]["id"])
            r.rb.dump["rules"][rid]["actions"] = [{"address": "/groups/82/action", "method": "PUT",
                                                   "body": {"on": False}}]
        return out
    sess.send = send  # type: ignore[method-assign]
    sw = _sw(r)
    with pytest.raises(WriteUnverified):
        r.be.install(_plan(r, Automation("lr", "lr", (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),))))
    sess.send = real  # type: ignore[method-assign]
    assert r.ours_on_bridge() == [], "a lost_race create was left on the bridge"
    assert [x for x in r.be.inspect(DEV_BRIDGE) if isinstance(x, Receipt)] == []


def test_lost_race_create_is_reverted_by_uninstall(r: R) -> None:
    rec = r.be.install(_plan(r, _mem(_sw(r), "a")))
    # rewrite the stored receipt's sensor create as lost_race (it landed with its tag)
    sid = _sensor_ids(rec)[0]
    ops = tuple(ReceiptOp(o.addr, o.kind, o.pre_image, o.post_image,
                          OpOutcome.lost_race if (o.addr.cls is Class.sensors and o.addr.id == sid) else o.outcome,
                          o.written, o.tag) for o in rec.ops)
    inv = r.w.inverse(Receipt(rec.receipt_id, rec.bridge_id, rec.automation_id, rec.created_at, rec.principal, ops,
                              rec.source_snapshot))
    assert Address(Class.sensors, sid) in [o.addr for o in inv.ops], inv.ops
    assert _rule_ids(rec)


def test_revert_preflights_a_lost_race_create(r: R) -> None:
    """A scene create that read back lost_race is deleted by the inverse, so it is pre-flighted: an
    edit made after the receipt refuses the plain revert (DIVERGED) instead of deleting the edit."""
    from hue_bridge_ui.control import DirectControl
    sess = r.w._session
    real = sess.send

    def send(method: str, path: str, body: Any = None) -> Any:
        out = real(method, path, body)
        if method == "POST" and path == "/scenes":
            r.rb.dump["scenes"][str(out[0]["success"]["id"])]["lights"] = ["8", "9"]  # raced before readback
        return out
    sess.send = send  # type: ignore[method-assign]
    rec = DirectControl({DEV_BRIDGE: r.w}, principal="ace").create_scene(DEV_BRIDGE, "s", ["8"])
    sess.send = real  # type: ignore[method-assign]
    assert [o.outcome for o in rec.ops] == [OpOutcome.lost_race]
    sid = rec.ops[0].addr.id
    r.rb.dump["scenes"][sid]["name"] = "edited by someone"
    with pytest.raises(WriteRefused) as e:
        r.w.revert(rec.receipt_id, principal="ace")
    assert e.value.reason == "preflight_diverged", e.value
    assert sid in r.rb.dump["scenes"]
