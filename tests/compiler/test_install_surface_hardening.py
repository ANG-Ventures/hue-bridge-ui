"""Install-surface hardening (gates every runtime `install()` surface): one reproducing test per finding,
each RED before its fix.

  compile    Hue Tap (ZGPSWITCH) buttonevent 34/16/17/18, modelled
  graph      a guard the loop does not write, but its helpers do
             a schedule command written earlier in the same rule
  writer     a delete judged with the plan's EARLIER creates
             an unknown create at a concrete address stays pinned to it
  backend    a partial uninstall is resumable
  model      int round-trip property over every int field
  same-second virtual writes: tests/compiler/test_live_samesecond.py
"""

from __future__ import annotations

import json
from dataclasses import fields
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hue_bridge_ui.backend import BridgeView, Reason
from hue_bridge_ui.backend.hue_v1_rules.compiler import compile_automation
from hue_bridge_ui.bridge.client import BridgeError
from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.receipts import OpKind, OpOutcome
from hue_bridge_ui.core.tag import tag_of
from hue_bridge_ui.model import automation as am
from hue_bridge_ui.model.automation import (
    Automation, Behavior, Button, Gesture, GroupPower, ModelError, SetGroup, SetVirtual, Toggle, Virtual,
    VirtualIs, VirtualValue, from_json, to_json,
)
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteFailed, WriteRefused
from hue_bridge_ui.writer.writer import Op, Plan
from tests.conftest import live_tag
from tests.compiler.test_install import R, _plan, _sw, r  # noqa: F401  (r is the fixture)
from tests.compiler.test_identity_by_creation_tag import _mem, _reason, _rule_ids, _sensor_ids, _sview


def _with(v: BridgeView, extra: dict[tuple[Class, str], Resource]) -> BridgeView:
    res = {**v.resources, **extra}
    out: BridgeView = type(v)(v.bridge_id, res, v.capabilities, v.our_key_tokens, v.receipts, v.localtime)
    return out


# ======================================================================== Hue Tap
def _tap_view() -> BridgeView:
    v = _sview({"12": "ZGPSwitch"})
    return _with(v, {(Class.sensors, "12"): Resource(Class.sensors, "12", {
        **v.resources[(Class.sensors, "12")].body, "modelid": "ZGPSWITCH"})})


@pytest.mark.parametrize("button,code", [(1, "34"), (2, "16"), (3, "17"), (4, "18")])
def test_hue_tap_press_compiles_to_its_own_encoding(button: int, code: str) -> None:
    a = Automation("t", "t", (Behavior(Button("12", button, Gesture.press), (SetGroup("82", on=True),)),))
    plan = compile_automation(a, _tap_view())
    (rule,) = [o.body for o in plan.ops if o.addr.cls is Class.rules]
    assert rule["conditions"][:2] == [
        {"address": "/sensors/12/state/buttonevent", "operator": "eq", "value": code},
        {"address": "/sensors/12/state/lastupdated", "operator": "dx"}], rule


@pytest.mark.parametrize("gesture", [Gesture.hold, Gesture.short_release, Gesture.long_release])
def test_hue_tap_has_no_release_or_hold(gesture: Gesture) -> None:
    """A Tap reports one event per press: no release, no hold. Anything but `press` is refused."""
    a = Automation("t", "t", (Behavior(Button("12", 1, gesture), (SetGroup("82", on=True),)),))
    assert _reason(a, _tap_view()) is Reason.UNSUPPORTED


def test_hue_tap_has_four_buttons() -> None:
    a = Automation("t", "t", (Behavior(Button("12", 5, Gesture.press), (SetGroup("82", on=True),)),))
    assert _reason(a, _tap_view()) is Reason.UNSUPPORTED


# ======================================================================== helper-written guard
def _guard_loop_view(helpers: bool = True) -> BridgeView:
    """Foreign A/B swap two CLIP statuses 100/101 a second apart, A only while group 7 is on, B only
    while it is off. Neither writes group 7; helper rules H1/H2 do, on each status write. Foreign E
    seeds the loop when group 82 turns on."""
    def st(sid: str) -> dict[str, Any]:
        return {"address": f"/sensors/{sid}/state", "method": "PUT", "body": {"status": 1}}

    def g7(on: bool) -> dict[str, Any]:
        return {"address": "/groups/7/action", "method": "PUT", "body": {"on": on}}

    def cond(sid: str, on: str) -> list[dict[str, Any]]:
        return [{"address": f"/sensors/{sid}/state/status", "operator": "eq", "value": "1"},
                {"address": f"/sensors/{sid}/state/lastupdated", "operator": "ddx", "value": "PT00:00:01"},
                {"address": "/groups/7/state/any_on", "operator": "eq", "value": on}]
    rules: dict[str, dict[str, Any]] = {
        "30": {"conditions": [{"address": "/groups/82/state/any_on", "operator": "eq", "value": "true"},
                              {"address": "/groups/82/state/any_on", "operator": "dx"}], "actions": [st("100")]},
        "31": {"conditions": cond("100", "true"), "actions": [st("101")]},
        "32": {"conditions": cond("101", "false"), "actions": [st("100")]},
    }
    if helpers:
        rules["33"] = {"conditions": [{"address": "/sensors/100/state/lastupdated", "operator": "dx"}],
                       "actions": [g7(True)]}
        rules["34"] = {"conditions": [{"address": "/sensors/101/state/lastupdated", "operator": "dx"}],
                       "actions": [g7(False)]}
    v = _sview({"100": "CLIPGenericStatus", "101": "CLIPGenericStatus", "24": "ZLLSwitch"}, rules)
    return _with(v, {
        (Class.lights, "9"): Resource(Class.lights, "9", {"name": "l9", "type": "Extended color light",
                                                          "state": {"on": False}}),
        (Class.groups, "7"): Resource(Class.groups, "7", {"name": "g7", "type": "Room", "lights": ["9"],
                                                          "state": {"any_on": False, "all_on": False}})})


_ON82 = Automation("s", "s", (Behavior(Button("24", 1), (SetGroup("82", on=True),)),))


def test_loop_guard_written_by_reachable_helpers_is_a_loop() -> None:
    assert _reason(_ON82, _guard_loop_view()) is Reason.CYCLE


def test_loop_guard_nobody_writes_still_stops_the_loop() -> None:
    """Control: without H1/H2 nothing flips group 7, so A/B stop at the first guard (the XFDSns50 6/7
    shape, which `test_real_middle_baseline_is_not_refused` covers on the real dump)."""
    assert _reason(_ON82, _guard_loop_view(helpers=False)) is None


# ======================================================================== schedule command carry
_CMD_OFF = {"address": "/api/x/groups/82/action", "method": "PUT", "body": {"on": False}}
_CMD_UNRELATED = {"address": "/api/x/lights/9/state", "method": "PUT", "body": {"on": True}}


def _sched_view(actions: list[dict[str, Any]]) -> BridgeView:
    f = {"conditions": [{"address": "/groups/82/state/any_on", "operator": "eq", "value": "true"},
                        {"address": "/groups/82/state/any_on", "operator": "dx"}], "actions": actions}
    v: BridgeView = _sview({}, {"900": f}, {"5": {"command": _CMD_UNRELATED, "localtime": "PT00:00:01",
                                                  "status": "disabled"}})
    return v


_OFF_ON = Automation("h", "h", (Behavior(GroupPower("82", on=False), (SetGroup("82", on=True),)),))


def test_command_written_by_an_earlier_action_is_the_one_armed() -> None:
    v = _sched_view([{"address": "/schedules/5", "method": "PUT", "body": {"command": _CMD_OFF, "status": "disabled"}},
                     {"address": "/schedules/5", "method": "PUT", "body": {"status": "enabled"}}])
    assert _reason(_OFF_ON, v) is Reason.CYCLE


def test_unrelated_command_is_still_not_a_loop() -> None:
    v = _sched_view([{"address": "/schedules/5", "method": "PUT", "body": {"status": "enabled"}}])
    assert _reason(_OFF_ON, v) is None


_MEMBODY = {"name": "pin", "type": "CLIPGenericStatus", "modelid": "HueBridgeUIMemory", "swversion": "1.0",
            "uniqueid": "hue-bridge-ui-pin", "manufacturername": "hue_bridge_ui", "state": {"status": 0}}


# ======================================================================== delete deps
def test_delete_sees_a_rule_created_earlier_in_the_plan(r: R) -> None:
    rec = r.w.execute(Plan(DEV_BRIDGE, "lone", (Op(OpKind.create, Address(Class.sensors, "$ref:m"), _MEMBODY),)),
                      principal="ace")
    sid = rec.ops[0].addr.id  # ours, and nothing on the bridge references it
    n = len(r.rb.writes)
    plan = Plan(DEV_BRIDGE, "x", (
        Op(OpKind.create, Address(Class.rules, "$ref:r"), {
            "name": "r", "status": "enabled",
            "conditions": [{"address": "/groups/82/state/any_on", "operator": "eq", "value": "true"},
                           {"address": "/groups/82/state/any_on", "operator": "dx"}],
            "actions": [{"address": f"/sensors/{sid}/state", "method": "PUT", "body": {"status": 1}}]}),
        Op(OpKind.delete, Address(Class.sensors, sid), expect_tag=live_tag(r.rb, Class.sensors, sid))))
    with pytest.raises(WriteRefused) as e:
        r.w.execute(plan, principal="ace", confirm=f"delete /sensors/{sid}")
    assert e.value.reason == "dependency", e.value
    assert r.rb.writes[n:] == [], "refused at validation: nothing sent"


# ======================================================================== pinned address
def test_unknown_create_at_a_known_address_is_never_repointed(r: R) -> None:
    """Repro: POST /sensors returns 50, its readback fails -> unknown create AT 50.
    50 is deleted; a foreign sensor 51 carries a copy of its tag. resolve_unknown leaves 51 alone
    and reap_partial deletes nothing."""
    real = r.w._pre_image

    def flaky(addr: Address) -> Any:
        if addr.cls is Class.sensors:
            raise BridgeError(f"{DEV_BRIDGE}: ReadTimeout on GET sensors/{addr.id}")
        return real(addr)
    r.w._pre_image = flaky  # type: ignore[method-assign]
    with pytest.raises(WriteFailed) as e:
        r.w.execute(Plan(DEV_BRIDGE, "auto:pin", (Op(OpKind.create, Address(Class.sensors, "$ref:m"), _MEMBODY),),
                         cleanup_on_failure=True), principal="ace")
    r.w._pre_image = real  # type: ignore[method-assign]
    rec = r.w.store.get(e.value.receipt_id)
    assert rec is not None and rec.ops[0].outcome is OpOutcome.unknown and not rec.ops[0].addr.is_ref
    sid = rec.ops[0].addr.id
    copied = r.rb.dump["sensors"][sid]
    other = r.rb.add_sensor({**{k: v for k, v in copied.items() if k != "state"}, "uniqueid": "copy"})
    r.rb.dump["sensors"].pop(sid)  # someone deletes 50; a foreign 51 carries a copy of its tag
    assert other != sid and tag_of(Resource(Class.sensors, other, r.rb.dump["sensors"][other])) == rec.ops[0].tag
    n = len(r.rb.writes)
    assert r.w.resolve_unknown() == []
    after = r.w.store.get(rec.receipt_id)
    assert after is not None and after.ops[0].outcome is OpOutcome.unknown and after.ops[0].addr.id == sid
    r.be.reap_partial(DEV_BRIDGE)
    assert other in r.rb.dump["sensors"], "the foreign copy was deleted"
    assert [x for x in r.rb.writes[n:] if x[0] == "DELETE"] == []


def test_unknown_create_at_its_address_is_still_claimed(r: R) -> None:
    """Control: the same failed readback, the sensor still at its returned id: claimed, then reverted."""
    real = r.w._pre_image
    calls = {"n": 0}

    def flaky(addr: Address) -> Any:
        if addr.cls is Class.sensors and calls["n"] == 0:
            calls["n"] += 1
            raise BridgeError(f"{DEV_BRIDGE}: ReadTimeout on GET sensors/{addr.id}")
        return real(addr)
    r.w._pre_image = flaky  # type: ignore[method-assign]
    with pytest.raises(WriteFailed) as e:
        r.w.execute(Plan(DEV_BRIDGE, "pin", (Op(OpKind.create, Address(Class.sensors, "$ref:m"), _MEMBODY),)),
                    principal="ace")
    r.w._pre_image = real  # type: ignore[method-assign]
    rec = r.w.store.get(e.value.receipt_id)
    assert rec is not None
    sid = rec.ops[0].addr.id
    assert [x.receipt_id for x in r.w.resolve_unknown()] == [rec.receipt_id]
    got = r.w.store.get(rec.receipt_id)
    assert got is not None and got.ops[0].outcome is OpOutcome.ok and got.ops[0].addr.id == sid


# ======================================================================== resumable uninstall
def test_partial_uninstall_resumes(r: R) -> None:  # the original repro
    before = r.structure()
    rec = r.be.install(_plan(r, Automation("tg", "tg", (Behavior(Button(_sw(r), 1), (Toggle("82"),)),))))
    rules = _rule_ids(rec)
    assert len(rules) == 2
    first = {"seen": 0}

    def reject(method: str, path: str, body: Any) -> Any:
        if method == "DELETE" and path.startswith("/rules/"):
            first["seen"] += 1
            if first["seen"] == 2:
                return [{"error": {"type": 901, "address": path, "description": "busy"}}]
        return None
    r.rb.reject_next = reject
    with pytest.raises(WriteFailed):
        r.be.uninstall(rec)
    r.rb.reject_next = None
    assert sum(rid in r.rb.dump["rules"] for rid in rules) == 1, "one rule removed, one left"
    r.be.uninstall(rec)  # the retry finishes the job
    assert not any(rid in r.rb.dump["rules"] for rid in rules)
    sw_free = json.loads(r.structure())
    sw_free["sensors"] = {k: v for k, v in sw_free["sensors"].items() if v.get("uniqueid") != "standin-x"}
    want = json.loads(before)
    assert sw_free["rules"] == want["rules"]
    assert r.ours_on_bridge() == []


# ======================================================================== ints
_INTS = st.integers(min_value=-(2 ** 31), max_value=2 ** 31 - 1)


@settings(max_examples=60, deadline=None)
@given(v=_INTS, w=_INTS, init=_INTS, after=st.integers(min_value=0, max_value=86399))
def test_int_fields_round_trip(v: int, w: int, init: int, after: int) -> None:
    a = Automation("i", "i", (Behavior(VirtualValue("@x", v, after_s=after), (SetVirtual("@x", w),),
                                       (VirtualIs("@x", "gt", v),)),),
                   virtuals=(Virtual("x", initial=init),))
    back = from_json(json.loads(json.dumps(to_json(a))))
    assert back == a


@settings(max_examples=40, deadline=None)
@given(bad=st.one_of(st.none(), st.booleans(), st.floats(allow_nan=False), st.text(max_size=3)))
def test_virtual_value_rejects_every_non_int(bad: Any) -> None:
    src = {"id": "a", "name": "A", "programs": [{"kind": "behavior",
                                                "trigger": {"kind": "virtual_value", "sensor": "50", "value": bad},
                                                "actions": [{"kind": "set_group", "group": "82", "on": True}]}]}
    with pytest.raises(ModelError):
        from_json(src)
    with pytest.raises(ModelError):
        VirtualIs("50", "eq", bad)


def test_every_after_s_field_is_required_int() -> None:
    """Every trigger with `after_s` validates it: None/False/"" never become 0."""
    classes: tuple[type[Any], ...] = (am.Presence, am.Dark, am.Daylight, am.VirtualValue, am.VirtualFlag)
    for cls in classes:
        assert any(f.name == "after_s" and f.type == "int" for f in fields(cls)), cls
        base: dict[str, Any] = {"sensor": "1", **({"value": 1} if cls is am.VirtualValue else {})}
        bads: tuple[Any, ...] = (None, False, "", "5", 1.5, -1)
        for bad in bads:
            with pytest.raises(ModelError):
                cls(**base, after_s=bad)
