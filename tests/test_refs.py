from __future__ import annotations

from collections import Counter

import pytest

from hue_bridge_ui.core.address import Address, Class, Resource, canonical, parse
from hue_bridge_ui.core.ownership import MappingView, OwnershipContext
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, Receipt, ReceiptOp
from hue_bridge_ui.core.refs import (
    COMPILED_ACTIONS,
    RefKind,
    RefsError,
    check_compiled,
    check_targets,
    check_v2_write,
    refs,
    reverse_refs,
)
from hue_bridge_ui.core.tag import make_tag, place_tag
from tests._fixtures import IPS, load_v1

REF_CLASSES = ("rules", "schedules", "resourcelinks", "scenes", "groups", "sensors", "lights")


def _all(ip: str) -> list[Resource]:
    d = load_v1(ip)
    return [Resource(Class(c), rid, body) for c in REF_CLASSES for rid, body in d[c].items()]


def test_baseline_parses_with_golden_counts(capsys: pytest.CaptureFixture[str]) -> None:
    totals: Counter[str] = Counter()
    errors = 0
    for ip in IPS:
        for res in _all(ip):
            try:
                for r in refs(res):
                    totals[f"{res.cls.value}.{r.kind.value}"] += 1
            except RefsError:
                errors += 1
    with capsys.disabled():
        print("\nrefs golden:", dict(sorted(totals.items())))
    assert errors == 0
    # SPEC DEVIATION (the spec says >= 2,990): the 10-19 baseline holds exactly 2,517
    # `conditions[]` entries across the four bridges (725 + 645 + 424 + 723; a raw count of
    # `"operator"` keys in the four v1_full.json files gives the same 2,517). Asserted exactly.
    assert totals["rules.trigger"] == 2517
    assert totals["rules.target"] == 1274
    assert totals["schedules.target"] == 94
    assert totals["resourcelinks.link"] == 955


def test_condition_refs_counted_per_condition() -> None:
    # refs() is a frozenset: two conditions on one address in one rule are one Ref (where differs → kept)
    n = sum(len(r["conditions"]) for ip in IPS for r in load_v1(ip)["rules"].values())
    got = sum(1 for ip in IPS for res in _all(ip) if res.cls is Class.rules
              for r in refs(res) if r.kind is RefKind.trigger)
    assert got == n


# each reference shape has a named case
SHAPES = [
    ("cond sensors status", "/sensors/12/state/status", RefKind.trigger),
    ("cond sensors lastupdated", "/sensors/12/state/lastupdated", RefKind.trigger),
    ("cond sensors buttonevent", "/sensors/12/state/buttonevent", RefKind.trigger),
    ("cond sensors presence", "/sensors/12/state/presence", RefKind.trigger),
    ("cond sensors dark", "/sensors/12/state/dark", RefKind.trigger),
    ("cond sensors daylight", "/sensors/12/state/daylight", RefKind.trigger),
    ("cond sensors expectedrotation", "/sensors/12/state/expectedrotation", RefKind.trigger),
    ("cond groups any_on", "/groups/3/state/any_on", RefKind.trigger),
]
ACTIONS = [
    ("act sensors state", "/sensors/12/state", {"status": 1}),
    ("act groups action", "/groups/3/action", {"scene": "AbCd1234", "transitiontime": 4}),
    ("act schedules", "/schedules/5", {"status": "enabled"}),
    ("act scenes", "/scenes/AbCd1234", {"storelightstate": True}),
]


@pytest.mark.parametrize("name,addr,kind", SHAPES, ids=[s[0] for s in SHAPES])
def test_condition_shape(name: str, addr: str, kind: RefKind) -> None:
    res = Resource(Class.rules, "1", {"conditions": [{"address": addr, "operator": "dx"}], "actions": []})
    (ref,) = refs(res)
    assert ref.kind is kind and canonical(ref.addr) == addr


@pytest.mark.parametrize("name,addr,body", ACTIONS, ids=[a[0] for a in ACTIONS])
def test_action_shape(name: str, addr: str, body: dict[str, object]) -> None:
    res = Resource(Class.rules, "1", {"conditions": [], "actions": [{"address": addr, "method": "PUT",
                                                                       "body": body}]})
    got = refs(res)
    assert any(r.kind is RefKind.target and canonical(r.addr) == addr for r in got)
    if "scene" in body:
        assert any(r.kind is RefKind.body_scene and r.addr == parse("/scenes/AbCd1234") for r in got)


def test_schedule_command_username_dropped() -> None:
    res = Resource(Class.schedules, "1", {"command": {"address": "/api/key:193f0277/sensors/204/state",
                                                      "method": "PUT", "body": {"status": 2}}})
    (ref,) = refs(res)
    assert canonical(ref.addr) == "/sensors/204/state"


@pytest.mark.parametrize(
    "body",
    [
        {"conditions": [{"address": "/lights/1/state/on", "operator": "eq", "value": "true"}], "actions": []},
        {"conditions": [], "actions": [{"address": "/groups/1/action", "method": "POST", "body": {}}]},
        {"conditions": [], "actions": [{"address": "/rules/1", "method": "PUT", "body": {}}]},
        {"conditions": [], "actions": [{"address": "/sensors/1/state", "method": "PUT", "body": {"scene": "x"}}]},
        {"conditions": "nope", "actions": []},
    ],
)
def test_unknown_shapes_raise(body: dict[str, object]) -> None:
    with pytest.raises(RefsError):
        refs(Resource(Class.rules, "1", body))


# ---- target-ownership rule -------------------------------------------------------------------

OUR = "key:0a0a0a0a"


class _Idx:
    def __init__(self, receipts: dict[tuple[Class, str], Receipt]) -> None:
        self.r = receipts

    def lookup(self, bridge_id: str, cls: Class, id: str) -> Receipt | None:
        return self.r.get((cls, id))


def _bridge() -> tuple[OwnershipContext, dict[str, Resource]]:
    t = make_tag()
    our_mem = Resource(Class.sensors, "50", {"name": place_tag(Class.sensors, "mem", t),
                                              "type": "CLIPGenericStatus"})
    foreign_mem = Resource(Class.sensors, "51", {"name": "XFDani[1]sn:state", "type": "CLIPGenericStatus"})
    zll = Resource(Class.sensors, "65", {"name": "Dimmer", "type": "ZLLSwitch", "uniqueid": "00:17:88-02"})
    grp = Resource(Class.groups, "3", {"name": "Kitchen", "lights": ["4"]})
    lamp = Resource(Class.lights, "4", {"name": "Lamp"})
    foreign_scene = Resource(Class.scenes, "FoReIgN000000001", {"owner": "key:193f0277", "lights": ["4"],
                                                                 "appdata": {"version": 0, "data": ""}})
    res = {"our_mem": our_mem, "foreign_mem": foreign_mem, "zll": zll, "grp": grp, "lamp": lamp,
           "foreign_scene": foreign_scene}
    view = MappingView({(r.cls, r.id): r for r in res.values()})
    rc = Receipt("rc", "B", "a", "t", "ace", (ReceiptOp(our_mem.address, OpKind.create, None, dict(our_mem.body),
                                                         OpOutcome.ok),))
    return OwnershipContext(frozenset({OUR}), _Idx({(Class.sensors, "50"): rc}), "B", view), res


def _rule(*actions: tuple[str, dict[str, object]], cond: str = "/sensors/65/state/buttonevent") -> Resource:
    return Resource(Class.rules, "$ref:r1", {
        "conditions": [{"address": cond, "operator": "eq", "value": "1002"}],
        "actions": [{"address": a, "method": "PUT", "body": b} for a, b in actions]})


def test_targets_ours_and_shared_state_pass_foreign_trigger_ok() -> None:
    c, _ = _bridge()
    r = _rule(("/sensors/50/state", {"status": 1}), ("/groups/3/action", {"on": True}),
              ("/lights/4/state", {"bri": 10}), ("/sensors/$ref:mem2/state", {"status": 0}))
    assert check_targets(r, c) == []


def test_foreign_target_refused_with_ownership_code() -> None:
    c, _ = _bridge()
    (v,) = check_targets(_rule(("/sensors/51/state", {"status": 1})), c)
    assert v.code == "OWNERSHIP"
    (v,) = check_targets(_rule(("/sensors/65/state", {"status": 1})), c)  # shared, but not a state subpath
    assert v.code == "OWNERSHIP"


def test_foreign_body_scene_refused() -> None:
    c, _ = _bridge()
    vs = check_targets(_rule(("/groups/3/action", {"scene": "FoReIgN000000001"})), c)
    assert [v.code for v in vs] == ["OWNERSHIP"] and vs[0].ref.kind is RefKind.body_scene


def test_missing_target() -> None:
    c, _ = _bridge()
    (v,) = check_targets(_rule(("/sensors/999/state", {"status": 1})), c)
    assert v.code == "MISSING"


def test_reverse_refs_finds_foreign_referrer() -> None:
    _, res = _bridge()
    foreign_rule = Resource(Class.rules, "9", {"owner": "key:193f0277", "conditions": [
        {"address": "/sensors/50/state/status", "operator": "eq", "value": "1"}], "actions": []})
    hits = reverse_refs(Address(Class.sensors, "50"), [foreign_rule, *res.values()])
    assert [(h.id, r.kind) for h, r in hits] == [("9", RefKind.trigger)]


# ---- compiled allowlist (no schedule/resourcelink authoring, PUT only) -----------------------

def test_compiled_allowlist_has_no_schedule_resourcelink_or_scene_put() -> None:
    classes = {cls for cls, _ in COMPILED_ACTIONS}
    assert Class.schedules not in classes and Class.resourcelinks not in classes
    assert Class.scenes not in classes and Class.config not in classes


def test_compiled_checks() -> None:
    ok = _rule(("/groups/3/action", {"scene": "AbCd1234"}), cond="/config/localtime")
    ok_body = dict(ok.body)
    ok_body["conditions"] = [{"address": "/config/localtime", "operator": "in", "value": "W124/T06:00:00/T09:00:00"}]
    assert check_compiled(Resource(Class.rules, "$ref:r", ok_body)) == []
    bad_sched = _rule(("/schedules/5", {"status": "enabled"}))
    assert [v.code for v in check_compiled(bad_sched)] == ["SHAPE"]
    bad_key = _rule(("/sensors/50/state", {"presence": True}))
    assert [v.code for v in check_compiled(bad_key)] == ["BODY"]
    sched = Resource(Class.schedules, "1", {"command": {"address": "/sensors/1/state", "method": "PUT",
                                                        "body": {"status": 1}}})
    assert [v.code for v in check_compiled(sched)] == ["SHAPE"]


def test_compiled_output_reparses_to_identical_addresses() -> None:
    r = _rule(("/groups/03/action", {"on": True}))
    for ref in refs(r):
        assert parse(canonical(ref.addr)) == ref.addr



# ---- v2 entertainment configurations ----------------------

_CFG_ID = "0d521b23-f55a-47cd-bf66-0de09f8318fb"


def _cfg(*v1: str) -> Resource:
    return Resource(Class.entertainment_configuration, _CFG_ID, {"light_services": [
        {"rid": f"00000000-0000-0000-0000-00000000000{i}", "rtype": "light", "id_v1": v} for i, v in enumerate(v1)]})


def test_entertainment_configuration_targets_member_lights() -> None:
    got = sorted(((r.where, r.addr, r.kind) for r in refs(_cfg("/lights/8", "/lights/23"))), key=lambda x: x[0])
    assert got == [("light_services[0]", Address(Class.lights, "8", ("state",)), RefKind.target),
                   ("light_services[1]", Address(Class.lights, "23", ("state",)), RefKind.target)]
    assert refs(Resource(Class.entertainment_configuration, _CFG_ID, {"light_services": []})) == frozenset()


@pytest.mark.parametrize("member", [
    {"rid": "x", "rtype": "light"},                          # rid not resolved to a v1 id
    {"rid": "x", "rtype": "entertainment", "id_v1": "/lights/8"},
    {"rid": "x", "rtype": "light", "id_v1": "/groups/8"},
    {"rid": "x", "rtype": "light", "id_v1": "/lights/8/state"},
    "not-an-object",
])
def test_entertainment_configuration_unresolved_member_raises(member: object) -> None:
    with pytest.raises(RefsError):
        refs(Resource(Class.entertainment_configuration, _CFG_ID, {"light_services": [member]}))


def test_entertainment_configuration_target_rule_members_are_shared_lights() -> None:
    res = {(Class.lights, "8"): Resource(Class.lights, "8", {"state": {}}),
           (Class.groups, "8"): Resource(Class.groups, "8", {"lights": ["8"]})}
    ctx = OwnershipContext(frozenset(), _NoReceipts(), "B", MappingView(res))
    assert check_targets(_cfg("/lights/8"), ctx) == []
    assert [v.code for v in check_targets(_cfg("/lights/99"), ctx)] == ["MISSING"]


class _NoReceipts:
    def lookup(self, bridge_id: str, cls: Class, id: str) -> Receipt | None:
        return None


@pytest.mark.parametrize("method,collection,body,ok", [
    ("POST", True, {"type": "entertainment_configuration", "metadata": {"name": "x"},
                    "configuration_type": "screen", "light_services": [], "locations": {}}, True),
    ("PUT", False, {"action": "start"}, True),
    ("PUT", False, {"action": "stop"}, True),
    ("PUT", False, {"metadata": {"name": "x"}, "light_services": [], "locations": {}}, True),
    ("DELETE", False, None, True),
    ("PUT", False, {"action": "start", "metadata": {}}, False),   # an action PUT carries nothing else
    ("PUT", False, {"action": "pause"}, False),
    ("PUT", False, {"stream_proxy": {"mode": "manual"}}, False),
    ("POST", False, {"metadata": {}}, False),
    ("PUT", True, {"action": "start"}, False),
    ("DELETE", True, None, False),
    ("DELETE", False, {"x": 1}, False),
    ("POST", True, {}, False),
    ("GET", False, None, False),
])
def test_v2_write_allowlist(method: str, collection: bool, body: dict[str, object] | None, ok: bool) -> None:
    assert (check_v2_write(method, collection, body) is None) is ok
