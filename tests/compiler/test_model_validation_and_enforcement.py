"""Model validation and its enforcement: one reproducing test per finding, grouped by class.

  model      virtual value ints, falsy after_s. Enforcement: every `int` field of every model class is
             type-checked at construction, as `bool` already is.
  graph      command written with the arm, legacy `time`, a foreign loop OUR rule sets off, ddx (other
             conditions are judged at expiry, not at the write)
  compile    Hue Tap encoding, raw `@gate`
  writer     delete dependencies judged on the state the plan leaves at that op, not the live state +
             "anything deleted anywhere in the plan"; revert holds the writer lock across preflight + execute
  identity   creating_op never matches a create recorded at another address
  drift      a rule is judged by the cross-automation references IT makes
"""

from __future__ import annotations

import json
import threading
from dataclasses import fields
from typing import Any

import pytest

from hue_bridge_ui.backend import BridgeView, CompileError, Reason
from hue_bridge_ui.backend.hue_v1_rules.compiler import compile_automation
from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, Receipt, ReceiptOp
from hue_bridge_ui.core.tag import creating_op, tag_check, tag_for
from hue_bridge_ui.model import automation as am
from hue_bridge_ui.model.automation import (
    Automation, Behavior, Button, Gesture, GroupPower, ModelError, Presence, Raw, RunAutomation, SetGroup,
    SetVirtual, Virtual, VirtualIs, VirtualValue, from_json,
)
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteRefused
from hue_bridge_ui.writer.writer import Op, Plan
from tests.conftest import live_tag
from tests.compiler.conftest import offline_rule_bridge
from tests.compiler.test_install import R, _plan, _sw, r  # noqa: F401  (r is the fixture)
from tests.compiler.test_model_detached_json import _view
from tests.compiler.test_identity_by_creation_tag import _hop, _mem, _reason, _rule_ids, _sensor_ids, _sview
from tests.fakebridge import synthetic_key


# ======================================================================== model
def _vv(value: Any) -> dict[str, Any]:
    return {"id": "a", "name": "A", "programs": [{"kind": "behavior",
                                                  "trigger": {"kind": "virtual_value", "sensor": "50", "value": value},
                                                  "actions": [{"kind": "set_group", "group": "82", "on": True}]}]}


@pytest.mark.parametrize("value", [None, "2", 2.0, True])
def test_virtual_value_must_be_an_int(value: Any) -> None:
    with pytest.raises(ModelError):
        from_json(_vv(value))
    with pytest.raises(ModelError):
        VirtualIs("50", "eq", value)


@pytest.mark.parametrize("after", [None, False, "", "5", 1.5])
def test_after_s_is_validated_even_when_falsy(after: Any) -> None:
    with pytest.raises(ModelError):
        Presence("10", present=False, after_s=after)


def _int_fields() -> list[tuple[type[Any], str, bool]]:
    out = []
    for cls in (*am._KINDS.values(), am.Virtual, am.Automation, am.Cycle):
        for f in fields(cls):
            if f.type in ("int", "int | None"):
                out.append((cls, f.name, f.type == "int"))
    return out


def test_int_field_scan_sees_the_fields() -> None:  # known-positive control for the property below
    names = {(c.__name__, n) for c, n, _ in _int_fields()}
    assert {("VirtualValue", "value"), ("VirtualIs", "value"), ("Presence", "after_s"), ("SetGroup", "bri"),
            ("Wait", "seconds"), ("Button", "button")} <= names, names


@pytest.mark.parametrize("cls,name,required", _int_fields(), ids=lambda x: getattr(x, "__name__", str(x)))
def test_every_int_field_refuses_a_non_int(cls: type[Any], name: str, required: bool) -> None:
    """Enforcement: an `int` field given a string, a float or a bool (and a required one given None)
    is a ModelError at construction, never a value the compiler stringifies."""
    good = _GOOD_LEAF[cls.__name__]
    cls(**good)  # the base instance is valid
    bad: list[Any] = ["1", 1.5, True] + ([None] if required else [])
    for v in bad:
        with pytest.raises(ModelError):
            cls(**{**good, name: v})


_P = (Behavior(Button("1", 1), (SetGroup("82", on=True),)),)
_GOOD_LEAF: dict[str, dict[str, Any]] = {
    "Button": {"sensor": "1", "button": 1}, "Rotary": {"sensor": "1"}, "Presence": {"sensor": "1"},
    "Dark": {"sensor": "1"}, "Daylight": {"sensor": "1"}, "GroupPower": {"group": "1"},
    "VirtualValue": {"sensor": "1", "value": 1}, "VirtualFlag": {"sensor": "1"},
    "TimeWindow": {"start": "01:00:00", "end": "02:00:00"}, "GroupIs": {"group": "1", "on": True},
    "PresenceIs": {"sensor": "1", "present": True}, "DarkIs": {"sensor": "1", "dark": True},
    "DaylightIs": {"sensor": "1", "daylight": True}, "VirtualIs": {"sensor": "1", "op": "eq", "value": 1},
    "FlagIs": {"sensor": "1", "flag": True}, "RecallScene": {"group": "1", "scene": "s"},
    "SetGroup": {"group": "1", "on": True}, "SetLight": {"light": "1", "on": True},
    "StepGroup": {"group": "1", "bri_inc": 1}, "Toggle": {"group": "1"}, "FadeOff": {"group": "1"},
    "Alert": {"group": "1"}, "EnableSensor": {"sensor": "1", "on": True}, "SetVirtual": {"sensor": "1", "value": 1},
    "SetFlag": {"sensor": "1", "flag": True}, "RunAutomation": {"gate_sensor": "1", "run": True},
    "Wait": {"seconds": 1}, "Raw": {"address": "/groups/1/action", "body": {"on": True}},
    "At": {"time": "06:30:00"}, "On": {"datetime": "2026-11-03T06:30:00"}, "Every": {"interval_s": 60},
    "Virtual": {"name": "v"}, "Automation": {"id": "a", "name": "A", "programs": _P},
    "Cycle": {"trigger": Button("1", 1), "steps": ((SetGroup("82", on=True),), (SetGroup("82", on=False),))},
}


# ======================================================================== cycle graph
_CMD_OFF = {"address": "/api/x/groups/82/action", "method": "PUT", "body": {"on": False}}
_CMD_UNRELATED = {"address": "/api/x/lights/9/state", "method": "PUT", "body": {"on": True}}


def test_command_written_with_the_arm_is_the_one_analysed() -> None:
    a, v = _hop({"command": _CMD_UNRELATED}, {"localtime": "PT00:00:01", "command": _CMD_OFF})
    assert _reason(a, v) is Reason.CYCLE
    a, v = _hop({"command": _CMD_UNRELATED}, {"localtime": "PT00:00:01", "command": {"address": "nope"}})
    assert _reason(a, v) is Reason.CYCLE_UNKNOWN, "an unreadable written command is a wildcard"
    a, v = _hop({"command": _CMD_OFF}, {"localtime": "PT00:00:01", "command": _CMD_UNRELATED})
    assert _reason(a, v) is None, "the replaced command is the one the timer runs"


def test_legacy_time_attribute_arms_the_schedule() -> None:
    a, v = _hop({"command": _CMD_OFF, "status": "enabled"}, {"time": "PT00:00:01"})
    assert _reason(a, v) is Reason.CYCLE


def _flag_loop_view(extra_rules: dict[str, dict[str, Any]] | None = None) -> BridgeView:
    """Two dormant foreign rules exchange flag writes on CLIP flags 10/11 and toggle group 1;
    foreign rule 19 seeds flag 10 whenever group 82 turns on."""
    def fl(sid: str) -> dict[str, Any]:
        return {"address": f"/sensors/{sid}/state/flag", "operator": "eq", "value": "true"}

    def lu(sid: str) -> dict[str, Any]:
        return {"address": f"/sensors/{sid}/state/lastupdated", "operator": "dx"}

    def put(sid: str) -> dict[str, Any]:
        return {"address": f"/sensors/{sid}/state", "method": "PUT", "body": {"flag": True}}
    rules = {
        "19": {"conditions": [{"address": "/groups/82/state/any_on", "operator": "eq", "value": "true"},
                              {"address": "/groups/82/state/any_on", "operator": "dx"}], "actions": [put("10")]},
        "20": {"conditions": [fl("10"), lu("10")],
               "actions": [put("11"), {"address": "/groups/1/action", "method": "PUT", "body": {"on": True}}]},
        "21": {"conditions": [fl("11"), lu("11")],
               "actions": [put("10"), {"address": "/groups/1/action", "method": "PUT", "body": {"on": False}}]},
        **(extra_rules or {}),
    }
    v = _sview({"10": "CLIPGenericFlag", "11": "CLIPGenericFlag", "24": "ZLLSwitch"}, rules)
    res = dict(v.resources)
    res[(Class.groups, "1")] = Resource(Class.groups, "1", {"name": "g1", "type": "Room", "lights": ["9"],
                                                            "state": {"any_on": False, "all_on": False}})
    out: BridgeView = type(v)(v.bridge_id, res, v.capabilities, v.our_key_tokens, v.receipts, v.localtime)
    return out


_ON82 = Automation("s", "s", (Behavior(Button("24", 1), (SetGroup("82", on=True),)),))


def test_foreign_loop_our_rule_sets_off_is_refused() -> None:
    assert _reason(_ON82, _flag_loop_view()) is Reason.CYCLE


def test_unrelated_foreign_loop_is_ignored() -> None:
    """The same foreign loop, but nothing of ours reaches it: not ours to refuse."""
    v = _flag_loop_view()
    res = {k: x for k, x in v.resources.items() if k != (Class.rules, "19")}
    v = type(v)(v.bridge_id, res, v.capabilities, v.our_key_tokens, v.receipts, v.localtime)
    assert _reason(_ON82, v) is None


def test_foreign_pair_that_needs_a_state_both_ways_is_not_a_loop() -> None:
    """The shape of the Middle baseline's XFDSns50 rules 6/7: they reset each other only while group 82
    is on (6) / off (7), and neither writes group 82: they cannot alternate by themselves."""
    def r(on: str, op: str, val: str, to: int) -> dict[str, Any]:
        return {"conditions": [{"address": "/groups/82/state/any_on", "operator": "eq", "value": on},
                               {"address": "/sensors/50/state/status", "operator": op, "value": val},
                               {"address": "/sensors/24/state/lastupdated", "operator": "stable",
                                "value": "PT00:00:05"}],
                "actions": [{"address": "/sensors/50/state", "method": "PUT", "body": {"status": to}}]}
    v = _sview({"50": "CLIPGenericStatus", "24": "ZLLSwitch"},
               {"6": r("true", "lt", "1000", 1000), "7": r("false", "eq", "1000", 0)})
    assert _reason(_ON82, v) is None


def test_real_middle_baseline_is_not_refused() -> None:
    """Against the real Middle rule set (796-rule baseline family, 6/7 included), turning group 82 on and
    off compiles: the reachability check finds no loop the baseline does not have."""
    rb = offline_rule_bridge(synthetic_key(), synthetic_key())
    res = {(c, str(i)): Resource(c, str(i), b) for c in (Class.lights, Class.groups, Class.scenes, Class.rules,
                                                         Class.schedules, Class.sensors)
           for i, b in (rb.dump.get(c.value) or {}).items()}
    v = _view({}, [])
    v = type(v)(v.bridge_id, res, v.capabilities, v.our_key_tokens, v.receipts, v.localtime)
    sw = next(i for i, b in rb.dump["sensors"].items() if str(b.get("type", "")).endswith("Switch"))
    for on in (True, False):
        a = Automation("b", "b", (Behavior(Button(sw, 1), (SetGroup("82", on=on),)),))
        assert _reason(a, v) is None, on


def test_delayed_rule_conditions_are_judged_at_expiry() -> None:
    """Foreign F: light 8 bri `ddx` + group 82 off -> group 1 (light 9) on. Ours, on group 1 turning on:
    group 1 off, then 82 bri WITH on (82 is on at that write, so F's `any_on eq false` fails then), then
    82 off. At F's expiry 82 is off: F fires, group 1 turns on, ours runs again. Only the delayed edge
    closes the loop (ours never triggers itself: it turns group 1 OFF)."""
    f = {"conditions": [{"address": "/lights/8/state/bri", "operator": "ddx", "value": "PT00:00:01"},
                        {"address": "/groups/82/state/any_on", "operator": "eq", "value": "false"}],
         "actions": [{"address": "/groups/1/action", "method": "PUT", "body": {"on": True}}]}
    v = _sview({}, {"900": f})
    res = dict(v.resources)
    res[(Class.groups, "1")] = Resource(Class.groups, "1", {"name": "g1", "type": "Room", "lights": ["9"],
                                                            "state": {"any_on": False, "all_on": False}})
    v = type(v)(v.bridge_id, res, v.capabilities, v.our_key_tokens, v.receipts, v.localtime)
    a = Automation("d", "d", (Behavior(GroupPower("1", on=True),
                                       (SetGroup("1", on=False), SetGroup("82", on=True, bri=100),
                                        SetGroup("82", on=False))),))
    assert _reason(a, v) is Reason.CYCLE
    # control: without the bri write F has no edge from ours at all
    b = Automation("d", "d", (Behavior(GroupPower("1", on=True), (SetGroup("1", on=False), SetGroup("82", on=False))),))
    assert _reason(b, v) is None


# ======================================================================== compile
def test_hue_tap_is_unsupported() -> None:
    v = _sview({"12": "ZGPSwitch"})
    res = dict(v.resources)
    res[(Class.sensors, "12")] = Resource(Class.sensors, "12", {**res[(Class.sensors, "12")].body,
                                                                "modelid": "ZGPSWITCH"})
    v = type(v)(v.bridge_id, res, v.capabilities, v.our_key_tokens, v.receipts, v.localtime)
    # a Tap reports a press only (modelled in test_install_surface_hardening.py); a release is refused
    a = Automation("t", "t", (Behavior(Button("12", 1, Gesture.short_release), (SetGroup("82", on=True),)),))
    assert _reason(a, v) is Reason.UNSUPPORTED


def test_raw_gate_write_resolves_like_a_typed_one() -> None:
    v = _sview({"1": "ZLLSwitch"})
    a = Automation("g", "g", (Behavior(Button("1", 1), (Raw("/sensors/@gate/state", {"flag": False}),)),),
                   gated=True)
    plan = compile_automation(a, v)
    acts = [act for o in plan.ops if o.addr.cls is Class.rules for act in o.body["actions"]]
    assert {"address": "/sensors/$ref:gate/state", "method": "PUT", "body": {"flag": False}} in acts, acts
    a = Automation("g", "g", (Behavior(Button("1", 1), (Raw("/sensors/@gate/state", {"flag": False}),)),))
    assert _reason(a, v) is Reason.MISSING, "an ungated automation has no @gate"


# ======================================================================== writer: delete dependencies
_RULE_COND = [{"address": "/groups/82/state/any_on", "operator": "eq", "value": "true"},
              {"address": "/groups/82/state/any_on", "operator": "dx"}]


def test_revert_of_a_modify_that_added_a_reference_is_not_refused(r: R) -> None:
    """A receipt creates a sensor and points an existing rule of ours at it. Its inverse restores the
    rule first, then deletes the sensor: at the delete nothing references it any more."""
    base = r.w.execute(Plan(DEV_BRIDGE, "base", (Op(OpKind.create, Address(Class.rules, "$ref:r"), {
        "name": "r", "status": "enabled", "conditions": _RULE_COND,
        "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True}}]}),)), principal="ace")
    rid = base.ops[0].addr.id
    body = {"name": "m", "type": "CLIPGenericStatus", "modelid": "HueBridgeUIMemory", "swversion": "1",
            "uniqueid": "hue-bridge-ui-r7dep", "manufacturername": "hue_bridge_ui", "state": {"status": 0}}
    rec = r.w.execute(Plan(DEV_BRIDGE, "point", (
        Op(OpKind.create, Address(Class.sensors, "$ref:m"), body),
        Op(OpKind.modify, Address(Class.rules, rid), {"actions": [
            {"address": "/sensors/$ref:m/state", "method": "PUT", "body": {"status": 1}}]},
           expect_tag=live_tag(r.rb, Class.rules, rid)))), principal="ace")
    sid = rec.ops[0].addr.id
    out = r.w.revert(rec.receipt_id, principal="ace")
    assert all(o.outcome is OpOutcome.ok for o in out.ops), out.ops
    assert sid not in r.rb.dump["sensors"]
    assert r.rb.dump["rules"][rid]["actions"][0]["address"] == "/groups/82/action"


def test_sensor_delete_before_its_referencing_rule_is_refused(r: R) -> None:
    rec = r.be.install(_plan(r, _mem(_sw(r), "dd")))
    sid, rid = _sensor_ids(rec)[0], _rule_ids(rec)[0]
    sent: list[tuple[str, str]] = []

    def reject(method: str, path: str, body: Any) -> Any:
        sent.append((method, path))
        if method == "DELETE" and path == f"/rules/{rid}":
            return [{"error": {"type": 901, "address": path, "description": "busy"}}]
        return None
    r.rb.reject_next = reject
    plan = Plan(DEV_BRIDGE, "x", (Op(OpKind.delete, Address(Class.sensors, sid), expect_tag=live_tag(r.rb, Class.sensors, sid)),
                                  Op(OpKind.delete, Address(Class.rules, rid), expect_tag=live_tag(r.rb, Class.rules, rid))))
    with pytest.raises(WriteRefused) as e:
        r.w.execute(plan, principal="ace", _internal_delete=True)
    r.rb.reject_next = None
    assert e.value.reason == "dependency", e.value
    assert sid in r.rb.dump["sensors"] and rid in r.rb.dump["rules"]
    assert not [s for s in sent if s[0] == "DELETE"], sent
    # bundle, then rules, then sensors is still accepted (the revert order)
    bid = next(o.addr.id for o in rec.ops if o.addr.cls is Class.resourcelinks)
    bundle = Op(OpKind.delete, Address(Class.resourcelinks, bid), expect_tag=live_tag(r.rb, Class.resourcelinks, bid))
    r.w.execute(Plan(DEV_BRIDGE, "y", (bundle, *reversed(plan.ops))), principal="ace", _internal_delete=True)
    assert sid not in r.rb.dump["sensors"] and rid not in r.rb.dump["rules"]


# ======================================================================== writer: revert lock
def test_revert_holds_the_writer_lock_across_preflight(r: R) -> None:
    light = Address(Class.lights, "8", ("state",))
    r.w.execute(Plan(DEV_BRIDGE, "pre", (Op(OpKind.modify, light, {"on": True, "bri": 50}, expect_tag=None),)),
                principal="ace")
    rec = r.w.execute(Plan(DEV_BRIDGE, "r", (Op(OpKind.modify, light, {"on": True, "bri": 100}, expect_tag=None),)),
                      principal="ace")
    real = r.w.preflight
    other: dict[str, Any] = {}

    def edit() -> None:
        other["rec"] = r.w.execute(Plan(DEV_BRIDGE, "new", (Op(OpKind.modify, light, {"on": True, "bri": 200},
                                                                 expect_tag=None),)), principal="ace")

    def paused(receipt: Receipt) -> Any:
        out = real(receipt)
        t = threading.Thread(target=edit)
        t.start()
        t.join(1.0)  # with the lock held this waits; without it the edit lands here
        other["thread"] = t
        return out
    r.w.preflight = paused  # type: ignore[method-assign]
    try:
        r.w.revert(rec.receipt_id, principal="ace")
    finally:
        r.w.preflight = real  # type: ignore[method-assign]
        other["thread"].join(10)
    assert r.rb.dump["lights"]["8"]["state"]["bri"] == 200, "the revert overwrote a newer edit of ours"


# ======================================================================== identity
def test_creating_op_never_matches_another_address() -> None:
    t = tag_for("rc_a", 0)
    rec = Receipt("rc_a", DEV_BRIDGE, "auto:a", "t", "ace",
                  (ReceiptOp(Address(Class.sensors, "50"), OpKind.create, None, {"name": "m " + t}, OpOutcome.ok,
                             None, t),), {})
    copy = Resource(Class.sensors, "51", {"name": "copy " + t})
    assert creating_op(copy, rec) is None
    assert not tag_check(copy, rec)
    assert creating_op(Resource(Class.sensors, "50", {"name": "m " + t}), rec) is not None


# ======================================================================== drift
def test_drift_judges_each_rule_by_its_own_references(r: R) -> None:
    sw = _sw(r)
    a = r.be.install(_plan(r, Automation("ga", "ga", (Behavior(Button(sw, 1), (SetGroup("82", on=True),)),),
                                         gated=True)))
    gate = _sensor_ids(a)[0]
    b = r.be.install(_plan(r, Automation("gb", "gb", (Behavior(Button(sw, 1), (RunAutomation(gate, False),)),
                                                      Behavior(Button(sw, 2), (SetGroup("82", on=True),))))))
    r.rb.dump["sensors"].pop(gate)  # someone deletes A's gate
    drifts = [d for d in r.be.check_drift(DEV_BRIDGE) if d.receipt_id == b.receipt_id]
    assert len(drifts) == 1, drifts
    users = [rid for rid in _rule_ids(b) if any(f"/sensors/{gate}/" in json.dumps(x)
                                                for x in r.rb.dump["rules"][rid]["actions"])]
    assert drifts[0].rule == f"/rules/{users[0]}" and drifts[0].disabled, drifts
    other = next(rid for rid in _rule_ids(b) if rid != users[0])
    assert r.rb.dump["rules"][other]["status"] == "enabled"


_ = (SetVirtual, Virtual, VirtualValue, tag_for)
