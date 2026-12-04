"""Compiler refusals, each with its stable reason code .

Every case compiles against a view built from the real Middle baseline (796 foreign rules
across 4 bridges; this one carries 128): nothing is written, so these are pure.
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from hue_bridge_ui.backend import BridgeView, CompileError, Reason, ReceiptSnapshot
from hue_bridge_ui.backend.hue_v1_rules.compiler import HUMAN_NAME_MAX, compile_automation, find_cycle
from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, Receipt, ReceiptOp
from hue_bridge_ui.model.automation import (
    Automation, Behavior, Button, GroupPower, Raw, RecallScene, SetGroup, SetVirtual, Virtual, VirtualValue,
)
from tests._fixtures import load_v1

BID = "EC5EEDFFFEAF55DC"
CAPS = {"rules": {"available": 122, "conditions": {"available": 1076}, "actions": {"available": 799}},
        "sensors": {"available": 204}, "resourcelinks": {"available": 50}}


def view(*, caps: dict[str, Any] | None = None, extra: dict[tuple[Class, str], Resource] | None = None,
         ours: tuple[tuple[Class, str], ...] = ()) -> BridgeView:
    d = load_v1("192.0.2.201")
    res = {(c, str(i)): Resource(c, str(i), b) for c in (Class.lights, Class.groups, Class.scenes, Class.rules,
                                                        Class.schedules, Class.sensors, Class.resourcelinks)
           for i, b in (d.get(c.value) or {}).items()}
    res.update(extra or {})
    by = {}
    for cls, id_ in ours:
        op = ReceiptOp(Address(cls, id_), OpKind.create, None, dict(res[(cls, id_)].body), OpOutcome.ok)
        by[(BID, cls, id_)] = Receipt("rc_x", BID, "auto:x", "", "ace", (op,))
    return BridgeView(BID, res, CAPS if caps is None else caps, frozenset({"key:web"}), ReceiptSnapshot(by), "2026-10-31T12:00:00")


SW = "24"  # Sam's Closet Switch (ZLLSwitch on Middle): read-only trigger


def one(*actions: Any, name: str = "t") -> Automation:
    return Automation("t", name, (Behavior(Button(SW, 1), tuple(actions)),))


def refused(src: Automation, v: BridgeView | None = None) -> CompileError:
    with pytest.raises(CompileError) as e:
        compile_automation(src, v or view())
    return e.value


def test_baseline_view_compiles_a_plain_program() -> None:
    plan = compile_automation(one(SetGroup("82", on=True)), view())
    assert len(plan.rules) == 1 and plan.delta == {"rules": 1, "resourcelinks": 1}


def test_foreign_action_address() -> None:
    # sensor 50 is iConnectHue's press-state memory (CLIPGenericStatus, no receipt): foreign
    e = refused(one(Raw("/sensors/50/state", {"status": 1})))
    assert e.reason is Reason.FOREIGN_ADDRESS, e
    e = refused(one(SetVirtual("50", 1)))
    assert e.reason is Reason.FOREIGN_ADDRESS, e


def test_structural_write_to_shared_light_is_off_the_allowlist() -> None:
    e = refused(one(Raw("/lights/8", {"name": "x"})))
    assert e.reason is Reason.ALLOWLIST, e


def test_foreign_scene_recall() -> None:
    scene = next(i for (c, i), r in view().resources.items() if c is Class.scenes and r.body.get("recycle") is False)
    e = refused(one(RecallScene("82", scene)))
    assert e.reason is Reason.FOREIGN_SCENE, e


def test_body_scene_to_non_ours_recycle_true() -> None:
    v = view()
    scene = next((i for (c, i), r in v.resources.items() if c is Class.scenes and r.body.get("recycle") is True), None)
    if scene is None:
        v = view(extra={(Class.scenes, "RecyC1"): Resource(Class.scenes, "RecyC1", {
            "name": "x", "lights": ["8"], "owner": "key:0face2cf", "recycle": True})})
        scene = "RecyC1"
    e = refused(one(RecallScene("82", scene)), v)
    assert e.reason is Reason.RECYCLE_TARGET, e


@pytest.mark.parametrize("addr,reason", [("/schedules/1", Reason.SCHEDULE_OP),
                                         ("/schedules/1/command", Reason.SCHEDULE_OP),
                                         ("/resourcelinks/1", Reason.RESOURCELINK_OP)])
def test_schedule_and_resourcelink_ops(addr: str, reason: Reason) -> None:
    e = refused(one(Raw(addr, {"status": "enabled"})))
    assert e.reason is reason, e


@pytest.mark.parametrize("raw,why", [
    (Raw("/groups/82/action", {"effect": "colorloop"}), "body key off the allowlist"),
    (Raw("/groups/82", {"name": "x"}), "structural group write"),
    (Raw("/groups/82/action", {"on": True}, method="GET"), "non-PUT"),
    (Raw("/config", {"name": "x"}), "config root"),
])
def test_put_outside_the_write_allowlist(raw: Raw, why: str) -> None:
    e = refused(one(raw))
    assert e.reason is Reason.ALLOWLIST, (why, e)


def test_name_over_32_after_tag_suffix() -> None:
    ok = "x" * (HUMAN_NAME_MAX - 3)  # "<name> r0" == HUMAN_NAME_MAX
    compile_automation(one(SetGroup("82", on=True), name=ok), view())
    e = refused(one(SetGroup("82", on=True), name=ok + "y"))
    assert e.reason is Reason.NAME_LENGTH, e


@pytest.mark.parametrize("avail,ok", [(5 + 1 - 1, False), (5 + 1, True), (5 + 1 + 1, True)])
def test_reserve_floor_by_bridge_reported_count(avail: int, ok: bool) -> None:
    # one rule, reserve 5: available = delta + reserve - 1 / +0 / +1
    caps = {"rules": {"available": avail, "conditions": {"available": 1000}, "actions": {"available": 1000}},
            "sensors": {"available": 100}, "resourcelinks": {"available": 50}}
    src = one(SetGroup("82", on=True))
    if ok:
        compile_automation(src, view(caps=caps))
    else:
        assert refused(src, view(caps=caps)).reason is Reason.CAPACITY


def test_capacity_without_a_reported_count_refuses() -> None:
    assert refused(one(SetGroup("82", on=True)), view(caps={})).reason is Reason.CAPACITY


def test_self_referencing_rule_set() -> None:
    src = Automation("t", "t", (Behavior(VirtualValue("@x", 1), (SetVirtual("@x", 1),)),), virtuals=(Virtual("x"),))
    e = refused(src)
    assert e.reason is Reason.CYCLE, e


def test_two_rules_of_ours_ping_pong() -> None:
    src = Automation("t", "t", (Behavior(VirtualValue("@a", 1), (SetVirtual("@b", 1),)),
                                Behavior(VirtualValue("@b", 1), (SetVirtual("@a", 1),))),
                     virtuals=(Virtual("a"), Virtual("b")))
    assert refused(src).reason is Reason.CYCLE


def _foreign_loop_view() -> BridgeView:
    """Two FOREIGN rules (iConnectHue's owner token, no receipt) that close a loop with ours:
    900: sensor 50 changes        -> room 82 on
    901: room 82 goes off (dx)    -> sensor 50 status 3
    901 is disabled: a disabled foreign rule can be enabled at any time, so it still counts."""
    r900 = {"name": "foreign a", "owner": "key:0face2cf", "status": "enabled", "recycle": False,
            "conditions": [{"address": "/sensors/50/state/lastupdated", "operator": "dx"}],
            "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True}}]}
    r901 = {"name": "foreign b", "owner": "key:0face2cf", "status": "disabled", "recycle": False,
            "conditions": [{"address": "/groups/82/state/any_on", "operator": "eq", "value": "false"},
                           {"address": "/groups/82/state/any_on", "operator": "dx"}],
            "actions": [{"address": "/sensors/50/state", "method": "PUT", "body": {"status": 3}}]}
    return view(extra={(Class.rules, "900"): Resource(Class.rules, "900", r900),
                       (Class.rules, "901"): Resource(Class.rules, "901", r901)})


# ours: when room 82 turns ON, turn it OFF -> 901 writes sensor 50 -> 900 turns 82 on -> ours
FLIP = Automation("t", "t", (Behavior(GroupPower("82", on=True), (SetGroup("82", on=False),)),))


def test_cycle_through_a_foreign_rule() -> None:
    e = refused(FLIP, _foreign_loop_view())
    assert e.reason is Reason.CYCLE, e
    assert "rules/901" in e.detail and "rules/900" in e.detail, e.detail


def test_same_program_without_the_foreign_rules_compiles() -> None:
    # control: the cycle is the foreign pair's doing, not a false positive of ours alone
    compile_automation(FLIP, view())


def test_find_cycle_reports_the_foreign_path() -> None:
    v = _foreign_loop_view()
    plan_body = {"conditions": [{"address": "/groups/82/state/any_on", "operator": "eq", "value": "true"},
                                {"address": "/groups/82/state/any_on", "operator": "dx"}],
                 "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": False}}]}
    path = find_cycle({"r0": plan_body}, v)
    assert path == ["r0", "rules/901", "rules/900", "r0"], path


def test_reason_codes_are_stable() -> None:
    assert {r.value for r in Reason} == {
        "FOREIGN_ADDRESS", "FOREIGN_SCENE", "SCHEDULE_OP", "RESOURCELINK_OP", "RECYCLE_TARGET", "CYCLE", "CYCLE_UNKNOWN",
        "CAPACITY", "ALLOWLIST", "NAME_LENGTH", "MISSING", "UNSUPPORTED", "RULE_LIMIT", "ID_POISONED",
        "SCHEDULE_KEY_MISSING", "LINK_FOREIGN", "LINK_CAP"}


def test_compiled_addresses_reparse_canonically() -> None:
    from hue_bridge_ui.core.address import canonical, parse
    plan = compile_automation(one(SetGroup("82", on=True), SetGroup("82", bri=9)), view())
    for op in plan.rules:
        for c in op.body["conditions"]:
            assert canonical(parse(c["address"])) == c["address"]
        for a in op.body["actions"]:
            assert canonical(parse(a["address"])) == a["address"]
    assert json.loads(json.dumps(plan.source_snapshot))["automation"]["id"] == "t"


# ---- the install's resourcelink bundle -------------------------------------
def test_bundle_is_the_last_create_and_links_exactly_the_plans_creates() -> None:
    from hue_bridge_ui.core.address import canonical
    from hue_bridge_ui.core.bundle import HUE_BRIDGE_UI_BUNDLE_CLASSID
    src = Automation("b", "bundle me", (Behavior(Button(SW, 1), (SetVirtual("@n", 1),)),), virtuals=(Virtual("n"),))
    plan = compile_automation(src, view())
    last = plan.ops[-1]
    assert last.addr.cls is Class.resourcelinks and last.addr.is_ref
    assert [o.addr.cls for o in plan.ops].count(Class.resourcelinks) == 1
    assert last.body["links"] == [canonical(o.addr) for o in plan.ops[:-1]]
    assert last.body == {"name": "bundle me", "description": "Hue Bridge UI automation b", "type": "Link",
                         "classid": HUE_BRIDGE_UI_BUNDLE_CLASSID, "recycle": False, "links": last.body["links"]}
    assert HUE_BRIDGE_UI_BUNDLE_CLASSID == 10500  # Hue Bridge UI's bundle classid
    assert all(o.body.get("recycle") is False for o in plan.ops)  # deleting our bundle GCs nothing


def test_link_cap_refused_over_64_entries() -> None:
    from hue_bridge_ui.core.bundle import BUNDLE_LINK_CAP
    caps = {**CAPS, "sensors": {"available": 500}}

    def src(n: int) -> Automation:  # n memory sensors + 1 rule = n + 1 bundle entries
        return Automation("cap", "cap", (Behavior(Button(SW, 1), (SetVirtual("@v0", 1),)),),
                          virtuals=tuple(Virtual(f"v{i}") for i in range(n)))
    ok = compile_automation(src(BUNDLE_LINK_CAP - 1), view(caps=caps))
    assert len(ok.ops[-1].body["links"]) == BUNDLE_LINK_CAP == 64
    e = refused(src(BUNDLE_LINK_CAP), view(caps=caps))
    assert e.reason is Reason.LINK_CAP and "65" in e.detail, e


def test_link_to_a_foreign_resource_refused_link_foreign() -> None:
    from hue_bridge_ui.backend.hue_v1_rules.compiler import check_bundle
    v = view()
    rid = next(i for (c, i), r in v.resources.items() if c is Class.rules)
    with pytest.raises(CompileError) as e:
        check_bundle(v, ["/rules/$ref:r0", f"/rules/{rid}"])
    assert e.value.reason is Reason.LINK_FOREIGN and f"/rules/{rid}" in e.value.detail, e.value


def test_link_to_a_foreign_recycle_true_resource_keeps_recycle_target() -> None:
    from hue_bridge_ui.backend.hue_v1_rules.compiler import check_bundle
    v = view()
    sid = next(i for (c, i), r in v.resources.items() if c is Class.scenes and r.body.get("recycle") is True)
    with pytest.raises(CompileError) as e:
        check_bundle(v, [f"/scenes/{sid}"])
    assert e.value.reason is Reason.RECYCLE_TARGET, e.value


def test_link_to_ours_is_allowed() -> None:
    from hue_bridge_ui.backend.hue_v1_rules.compiler import check_bundle
    from hue_bridge_ui.core.tag import make_tag
    rid = "990"
    mine = Resource(Class.rules, rid, {"name": f"mine {make_tag()}", "owner": "key:web", "conditions": [],
                                       "actions": []})
    v = view(extra={(Class.rules, rid): mine}, ours=((Class.rules, rid),))
    check_bundle(v, [f"/rules/{rid}", "/sensors/$ref:m"])


def test_bundle_name_and_description_lengths() -> None:
    from hue_bridge_ui.core.bundle import BUNDLE_DESCRIPTION_MAX, BUNDLE_DESCRIPTION_PREFIX, bundle_body, bundle_problems
    from hue_bridge_ui.core.tag import NAME_MAX, make_tag, place_tag
    longest = "x" * (HUMAN_NAME_MAX - 3)  # the longest automation name the rules allow ("<name> r0")
    plan = compile_automation(Automation("i" * 32, longest, (Behavior(Button(SW, 1), (SetGroup("82", on=True),)),)),
                              view())
    b = plan.ops[-1].body
    assert len(place_tag(Class.resourcelinks, b["name"], make_tag())) <= NAME_MAX
    assert len(b["description"]) == len("Hue Bridge UI automation ") + 32 <= BUNDLE_DESCRIPTION_MAX
    room = BUNDLE_DESCRIPTION_MAX - len(BUNDLE_DESCRIPTION_PREFIX)  # the id length that makes 64 chars
    assert any("description" in p for p in bundle_problems(bundle_body("n", "y" * (room + 1), ["/rules/1"])))  # 65
    assert bundle_problems(bundle_body("n", "y" * room, ["/rules/1"])) == []  # 64 chars
