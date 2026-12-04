"""Importer unit: the importer over every iConnectHue cluster in the 4-bridge baseline, the
per-cluster compiled size table, the default owner set, and the round trip
`source -> compile -> import -> source` over goldens 1-31 and 500 hypothesis examples."""

from __future__ import annotations

import json
from typing import Any

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hue_bridge_ui.backend import BridgeView, CompiledPlan
from hue_bridge_ui.backend.hue_v1_rules.compiler import compile_automation
from hue_bridge_ui.core.address import Class, Resource
from hue_bridge_ui.core.adopt import FORBIDDEN_IMPORT_LABELS, IMPORT_OWNER_LABELS_DEFAULT
from hue_bridge_ui.importer.cluster import ImportCapacity, clusters, owner_labels_from_env, propose
from hue_bridge_ui.importer.decompile import ImportUnsupported, decompile, normal_form
from hue_bridge_ui.model.automation import (
    Automation, Behavior, Button, Cycle, FlagIs, Gesture, GroupIs, RecallScene, SetGroup, StepGroup, TimeWindow,
    Toggle, Virtual, VirtualIs, SetVirtual, Wait,
)
from tests._fixtures import load_v1
from tests.compiler.test_purity import _golden_inputs

BRIDGES = {"192.0.2.193": "EC5EEDFFFEB09B94", "192.0.2.122": "EC5EEDFFFE1475F8",
           "192.0.2.93": "EC5EEDFFFE1D90AC", "192.0.2.201": "EC5EEDFFFEAF55DC"}
# the outcome per baseline cluster. `refused:<construct>` or
# `(original rules, compiled rules)`. Measured 2026-11-03 with this importer (max_len 3, coverage floor met,
# 0 divergent traces for every imported cluster). Conservative closure now refuses all live baseline
# clusters; independent closed synthetic controls still exercise successful imports.
EXPECTED: dict[tuple[str, str], tuple[int, int] | str] = {
    ("192.0.2.122", "Front House Dimmer"): "refused:outside_light_writer:3:/lights/3",
    ("192.0.2.122", "Guest Bathroom Dimmer"): "refused:outside_light_writer:1:/lights/3",
    ("192.0.2.122", "Kitchen and Living Room"): "refused:outside_light_writer:1:/lights/3",
    ("192.0.2.122", "Kai's Room Dimmer"): "refused:outside_light_writer:5:/lights/1",
    ("192.0.2.122", "Kai's Room Dimmer Wall"): "refused:outside_light_writer:4:/lights/1",
    ("192.0.2.122", "Hcenu Fgiezus Dimmer"): "refused:outside_light_writer:1:/lights/23",
    ("192.0.2.193", "Backyard Dimmer"): "refused:outside_light_writer:4:/lights/2",
    ("192.0.2.193", "Cabin Dimmer"): "refused:outside_light_writer:4:/lights/25",
    ("192.0.2.201", "Sam's Room Ifk Dimmer"): "refused:conflicting_write_overlap:70:/lights/3",
    ("192.0.2.201", "Living Room Ifk Dimmer"): "refused:outside_light_writer:70:/lights/3",
    ("192.0.2.201", "Mid Closet Dimmer"): "refused:outside_light_writer:62:/lights/24",
    ("192.0.2.201", "Fgiezus Ifk Dimmer"): "refused:outside_light_writer:70:/lights/3",
    ("192.0.2.93", "Sam's Bathroom Tap Dial"): "refused:outside_rule:same_trigger:6",
    ("192.0.2.93", "Sam's Room Tap Dial"): "refused:empty",
    ("192.0.2.93", "Jody’s Bathroom Dimmer"): "refused:owner",
    ("192.0.2.93", "Jody’s Room Dimmer Nightstand"): "refused:outside_light_writer:2:/lights/31",
    ("192.0.2.93", "Jody’s Room Dimmer Wall"): "refused:outside_light_writer:1:/lights/31",
    ("192.0.2.93", "Hue dimmer switch 6"): "refused:shared_memory",
    ("192.0.2.93", "Storage Room Dimmer"): "refused:outside_light_reader:170",
}


def baseline_view(ip: str, *, free: int = 250) -> BridgeView:
    d = load_v1(ip)
    res = {(c, str(i)): Resource(c, str(i), b) for c in (Class.lights, Class.groups, Class.scenes, Class.rules,
                                                        Class.schedules, Class.sensors, Class.resourcelinks)
           for i, b in (d.get(c.value) or {}).items()}
    res[(Class.config, "")] = Resource(Class.config, "", dict(d["config"]))
    # every class a plan creates must report a free count (the compiler refuses CAPACITY otherwise): rules,
    # sensors, and the bundle's resourcelink (a v1 bridge holds 64)
    caps = {"rules": {"available": free, "conditions": {"available": 9999}, "actions": {"available": 9999}},
            "sensors": {"available": 250 - len(d["sensors"])},
            "resourcelinks": {"available": 64 - len(d.get("resourcelinks") or {})}}
    return BridgeView(BRIDGES[ip], res, caps, frozenset({"key:web"}))


def _outcome(ip: str, name: str) -> tuple[int, int] | str:
    v = baseline_view(ip)
    c = next(x for x in clusters(v) if x.name == name)
    try:
        p = propose(v, c, reserve=0)
    except ImportUnsupported as e:
        return f"refused:{e.construct}"
    assert p.diffed, (name, p.diff.divergent[:3], p.diff.coverage_missing)
    return (p.original_rules, p.compiled_rules)


def test_default_owner_set_is_iconnecthue_only() -> None:
    assert IMPORT_OWNER_LABELS_DEFAULT == frozenset({"iConnectHue"})
    from hue_bridge_ui.importer.cluster import _label_matches
    for label in ("iConnectHue#iPhone", "iConnectHue#iPad", "iConnectHue#Pixel 9"):  # any iConnectHue key
        assert _label_matches(label, IMPORT_OWNER_LABELS_DEFAULT), label
    assert not _label_matches("Hue Essentials#iPhone", IMPORT_OWNER_LABELS_DEFAULT)
    assert not _label_matches("hue_bridge_ui#canary", IMPORT_OWNER_LABELS_DEFAULT)
    assert not FORBIDDEN_IMPORT_LABELS & IMPORT_OWNER_LABELS_DEFAULT
    for bad in ("canary", "web", "sched", "home-assistant"):
        assert bad in FORBIDDEN_IMPORT_LABELS
        assert not any(bad in x for x in IMPORT_OWNER_LABELS_DEFAULT)
    assert owner_labels_from_env({}) == IMPORT_OWNER_LABELS_DEFAULT
    assert owner_labels_from_env({"HUE_BRIDGE_UI_IMPORT_OWNER_LABELS": "canary"}) == frozenset({"canary"})


def test_every_baseline_cluster_is_listed() -> None:
    got = {(ip, c.name) for ip in BRIDGES for c in clusters(baseline_view(ip))}
    assert got == set(EXPECTED)
    per = {ip: sum(1 for (i, _) in got if i == ip) for ip in BRIDGES}
    assert per == {"192.0.2.193": 2, "192.0.2.122": 6, "192.0.2.93": 7, "192.0.2.201": 4}


@pytest.mark.parametrize("key", sorted(EXPECTED), ids=[f"{k[0]}:{k[1]}" for k in sorted(EXPECTED)])
def test_baseline_cluster(key: tuple[str, str]) -> None:
    """Imported (0 divergent, coverage floor met, compiled size recorded) or refused with a named reason."""
    assert _outcome(*key) == EXPECTED[key]


def test_size_table_settles_the_ratchet() -> None:
    """No Back cluster is closed on the live baseline (every dimmer's memory is read by a rule outside it:
    `shared_memory`), so the Back ratchet has no first import to start from and is not decided by capacity; the reserve exception
    is exercised on a closed fakebridge copy only (test_import_negatives). Every imported cluster elsewhere frees
    original - compiled rules."""
    on93 = {n: v for (ip, n), v in EXPECTED.items() if ip == "192.0.2.93"}
    assert on93 and not any(isinstance(v, tuple) for v in on93.values())
    assert all(isinstance(v, str) and v.startswith("refused:") for v in EXPECTED.values())
    v = _tiny({"1": _rule(_ON)}, ["/rules/1", "/sensors/10"])
    p = propose(v, clusters(v)[0], reserve=0)
    assert p.diffed and p.original_rules == p.compiled_rules == 1


def test_capacity_short_names_slots_to_free() -> None:
    from dataclasses import replace

    v = _tiny({"1": _rule(_ON)}, ["/rules/1", "/sensors/10"])
    v = replace(v, capabilities={**v.capabilities, "rules": {"available": 2}})
    c = clusters(v)[0]
    with pytest.raises(ImportCapacity) as e:
        propose(v, c, reserve=5)
    assert e.value.slots_to_free == 4 and "free 4 more" in str(e.value)


def test_owner_outside_the_set_refuses() -> None:
    v = baseline_view("192.0.2.201")
    c = next(x for x in clusters(v) if x.name == "Fgiezus Ifk Dimmer")
    with pytest.raises(ImportUnsupported) as e:
        propose(v, c, frozenset({"canary"}))
    assert e.value.construct == "owner"


# ------------------------------------------------------------------ round trip
def _resolved(plan: CompiledPlan, v: BridgeView) -> tuple[dict[str, Any], dict[str, Any]]:
    rules: dict[str, Any] = {}
    sensors: dict[str, Any] = {sid: dict(r.body) for (c, sid), r in v.resources.items() if c is Class.sensors}
    for o in plan.ops:
        body = json.loads(json.dumps(dict(o.body)))
        if o.addr.cls is Class.rules:
            rules[o.addr.id] = {**body, "status": "enabled"}
        else:
            sensors[o.addr.id] = body
    return rules, sensors


def _round_trip(src: Automation, v: BridgeView) -> None:
    rules, sensors = _resolved(compile_automation(src, v), v)
    got = decompile(rules, sensors, automation_id=src.id, name=src.name).source
    types = {sid: str(r.body.get("type", "")) for (c, sid), r in v.resources.items() if c is Class.sensors}
    assert normal_form(got, types) == normal_form(src, types)


GOLDENS = _golden_inputs()


@pytest.mark.parametrize("name,src,v", GOLDENS, ids=[g[0].removesuffix(".json") for g in GOLDENS])
def test_round_trip_golden(name: str, src: Automation, v: BridgeView) -> None:
    _round_trip(src, v)


def test_round_trip_covers_every_golden() -> None:
    assert len(GOLDENS) == 31


_V = GOLDENS[0][2]  # the Middle baseline view + one CLIPSwitch stand-in (900) + golden scene "Goldena"
_SW = "900"
_G = st.sampled_from(["82", "91"])
_ACT = st.one_of(
    st.builds(SetGroup, _G, on=st.booleans(), bri=st.one_of(st.none(), st.integers(1, 254)),
              transitiontime=st.one_of(st.none(), st.integers(0, 40))),
    st.builds(StepGroup, _G, bri_inc=st.integers(-254, 254).filter(bool), transitiontime=st.integers(0, 9)),
    st.builds(RecallScene, st.just("82"), st.just("Goldena")),
)
_RESTR = st.one_of(st.builds(GroupIs, _G, st.booleans()),
                   st.builds(TimeWindow, st.just("07:00:00"), st.just("22:30:00"),
                             st.sampled_from([(), ("mon", "fri"), ("sat", "sun")])))


@st.composite
def automations(draw: st.DrawFn) -> Automation:
    progs: list[Any] = []
    used: set[tuple[int, str]] = set()
    for _ in range(draw(st.integers(1, 3))):
        b = draw(st.integers(1, 4))
        g = draw(st.sampled_from([Gesture.short_release, Gesture.press, Gesture.hold, Gesture.long_release]))
        if (b, g.value) in used:
            continue
        used.add((b, g.value))
        trig = Button(_SW, b, g)
        kind = draw(st.sampled_from(["plain", "toggle", "wait", "cycle"]))
        restr = tuple(draw(st.lists(_RESTR, max_size=1)))
        if kind == "toggle":
            # a toggle restricted on its OWN group's power compiles one contradictory half (any_on eq x AND
            # eq not-x): two different sources, one compiled program. Not representable as a round trip.
            tg = draw(_G)
            restr = tuple(r for r in restr if not (isinstance(r, GroupIs) and r.group == tg))
            progs.append(Behavior(trig, (Toggle(tg),), restr))
        elif kind == "wait":
            progs.append(Behavior(trig, (draw(_ACT), Wait(draw(st.integers(1, 30))), draw(_ACT)), restr))
        elif kind == "cycle":
            steps = tuple((draw(_ACT),) for _ in range(draw(st.integers(2, 4))))
            progs.append(Cycle(trig, steps, restr, draw(st.one_of(st.none(), st.integers(2, 60)))))
        else:
            progs.append(Behavior(trig, tuple(draw(st.lists(_ACT, min_size=1, max_size=3))), restr))
    if draw(st.booleans()):
        progs.append(Behavior(Button(_SW, 4, Gesture.short_release) if (4, "short_release") not in used
                              else Button(_SW, 3, Gesture.long_release),
                              (SetVirtual("@mode", draw(st.integers(0, 3))),)))
        progs.append(Behavior(Button(_SW, 1, Gesture.press) if (1, "press") not in used
                              else Button(_SW, 2, Gesture.press),
                              (draw(_ACT),), (VirtualIs("@mode", "eq", draw(st.integers(0, 3))),)))
        return Automation("prop", "Prop", tuple(progs), virtuals=(Virtual("mode"),))
    return Automation("prop", "Prop", tuple(progs))


@settings(max_examples=500, deadline=None, suppress_health_check=[HealthCheck.too_slow])
@given(automations())
def test_round_trip_property(src: Automation) -> None:
    _round_trip(src, _V)


# ------------------------------------------------------------------ simulator fixes
# Each test was RED on 85fddcc. Three mechanisms: the decompiler is lossless or refuses (1), the simulator
# observes what a person sees (2), the cluster closure refuses and never silently excludes (3).
from hue_bridge_ui.sim.diff import diff  # noqa: E402

_BTN = [{"address": "/sensors/10/state/buttonevent", "operator": "eq", "value": "1002"},
        {"address": "/sensors/10/state/lastupdated", "operator": "dx"}]
_SW_10 = {"type": "ZLLSwitch", "modelid": "RWL021", "state": {"buttonevent": 1000, "lastupdated": "none"},
          "config": {"on": True}}


def _rule(actions: list[dict[str, Any]], extra: list[dict[str, Any]] | None = None,
          conds: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    return {"status": "enabled", "conditions": (conds if conds is not None else list(_BTN)) + (extra or []),
            "actions": [{"method": "PUT", **x} for x in actions]}


def _lw(lights: dict[str, dict[str, Any]], groups: dict[str, list[str]]) -> dict[str, Any]:
    return {"config": {}, "scenes": {}, "sensors": {"10": dict(_SW_10)},
            "lights": {k: {"state": dict(v)} for k, v in lights.items()},
            "groups": {g: {"lights": ls} for g, ls in groups.items()}}


def _diverges(world: dict[str, Any], orig: dict[str, Any], comp: dict[str, Any],
              o_sensors: dict[str, Any] | None = None, c_sensors: dict[str, Any] | None = None,
              mode_map: dict[str, str] | None = None) -> bool:
    r = diff(world, (orig, o_sensors or {}), (comp, c_sensors or {}), {"10": "switch"}, {"10": [1]}, max_len=1,
             mode_map=mode_map)
    return bool(r.divergent)


# 2 SIMULATOR -------------------------------------------------------------------------------------------
def test_sim_observes_colormode() -> None:
    w = _lw({"1": {"on": True, "ct": 300, "xy": [0.2, 0.2], "colormode": "ct"}}, {})
    assert _diverges(w, {"1": _rule([{"address": "/lights/1/state", "body": {"ct": 300}}])},
                     {"$ref:r0": _rule([{"address": "/lights/1/state", "body": {"xy": [0.2, 0.2]}}])})


def test_sim_group_0_is_every_light() -> None:
    w = _lw({"1": {"on": False}}, {})
    assert _diverges(w, {"1": _rule([{"address": "/groups/0/action", "body": {"on": True}}])}, {})


def test_sim_mixed_group_separates_any_on_from_all_on() -> None:
    w = _lw({"1": {"on": True}, "2": {"on": False}, "3": {"on": False}}, {"1": ["1", "2"]})
    act = [{"address": "/lights/3/state", "body": {"on": True}}]
    o = {"1": _rule(act, [{"address": "/groups/1/state/any_on", "operator": "eq", "value": "true"}])}
    c = {"$ref:r0": _rule(act, [{"address": "/groups/1/state/all_on", "operator": "eq", "value": "true"}])}
    assert _diverges(w, o, c)


def test_sim_a_loop_on_both_sides_is_a_divergence() -> None:
    mem = {"2": {"type": "CLIPGenericStatus", "state": {"status": 0, "lastupdated": "none"}, "config": {"on": True}}}
    loop = {"status": "enabled", "conditions": [{"address": "/sensors/2/state/lastupdated", "operator": "dx"}],
            "actions": [{"address": "/sensors/2/state", "body": {"status": 1}}]}
    w = _lw({"1": {"on": False}}, {})

    def side(on: bool) -> dict[str, Any]:
        return {"1": _rule([{"address": "/lights/1/state", "body": {"on": on}},
                            {"address": "/sensors/2/state", "body": {"status": 1}}]), "2": loop}
    assert _diverges(w, side(True), side(False), mem, mem, {"2": "2"})


def test_sim_runs_symbolic_rules_in_emit_order() -> None:
    w = _lw({"1": {"on": True, "bri": 100}}, {})
    o = {"1": _rule([{"address": "/lights/1/state", "body": {"bri": 30}}])}
    c = {"$ref:r2": _rule([{"address": "/lights/1/state", "body": {"bri": 20}}]),
         "$ref:r10": _rule([{"address": "/lights/1/state", "body": {"bri": 30}}])}
    assert not _diverges(w, o, c)  # r2 then r10: 30, as installed


# simulator soundness.
def test_sim_varies_action_target_power() -> None:
    w = _lw({"1": {"on": False, "bri": 100}}, {})
    assert _diverges(w, {"1": _rule([{"address": "/lights/1/state", "body": {"bri": 30}}])},
                     {"2": _rule([{"address": "/lights/1/state", "body": {"bri": 60}}])})


def test_sim_observes_each_gesture_event() -> None:
    w = _lw({"1": {"on": True}}, {})
    def event(code: int, on: bool) -> dict[str, Any]:
        return _rule([{"address": "/lights/1/state", "body": {"on": on}}],
                     conds=[{**_BTN[0], "value": str(code)}, _BTN[1]])
    releases = {"2": event(1002, True), "3": event(1003, True)}
    r = diff(w, ({"1": event(1000, False), **releases}, {}), (releases, {}),
             {"10": "switch"}, {"10": [1]}, max_len=1)
    assert r.divergent
    assert any("event:0" in d.trace[-1] for d in r.divergent)


def test_sim_scene_power_drives_guards() -> None:
    w = _lw({"1": {"on": True}}, {"1": ["1"]})
    w["scenes"] = {"s": {"lights": ["1"], "lightstates": {"1": {"on": False}}}}
    recall = _rule([{"address": "/groups/1/action", "body": {"scene": "s"}}],
                   conds=[{**_BTN[0], "value": "1000"}, _BTN[1]])
    guard = [{"address": "/groups/1/state/any_on", "operator": "eq", "value": "true"}]
    assert _diverges(w, {"1": recall, "2": _rule(_ON, guard)}, {"1": recall, "2": _rule(_ON)})


def test_sim_refuses_unknown_scene_power() -> None:
    w = _lw({"1": {"on": True}}, {"1": ["1"]})
    w["scenes"] = {"s": {"lights": ["1"]}}
    rules = {"1": _rule([{"address": "/groups/1/action", "body": {"scene": "s"}}])}
    with pytest.raises(ValueError, match="scene_power"):
        _diverges(w, rules, rules)


@pytest.mark.parametrize("stamp", ["2026-10-31T23:00:00", "2026-11-04T18:00:00"])
def test_sim_honors_supplied_clock(stamp: str) -> None:
    from hue_bridge_ui.sim.rules import Sim
    w = _lw({"1": {"on": False}}, {})
    w["config"]["localtime"] = stamp
    assert Sim(json.loads(json.dumps(w))).localtime() == stamp
    original = {"1": _rule(_ON, [{"address": "/config/localtime", "operator": "in",
                                 "value": "T07:00:00/T13:00:00"}])}
    # Use a direct target; _ON's group is deliberately absent in this world.
    original["1"]["actions"] = [{"address": "/lights/1/state", "body": {"on": True}}]
    compiled = {"2": _rule(original["1"]["actions"])}
    assert _diverges(w, original, compiled)


def test_sim_samples_restriction_boundaries() -> None:
    w = _lw({"1": {"on": False}}, {"1": ["1"]})
    w["config"]["localtime"] = "2026-10-31T12:00:00"
    def restricted(end: str) -> dict[str, Any]:
        return _rule(_ON, [{"address": "/config/localtime", "operator": "in",
                           "value": f"T07:00:00/T{end}"}])
    assert _diverges(w, {"1": restricted("13:00:00")}, {"2": restricted("22:00:00")})


def test_sim_refuses_timer_beyond_settlement_horizon() -> None:
    w = _lw({"1": {"on": False}}, {"1": ["1"]})
    w["config"].update({"localtime": "2026-10-31T12:00:00", "UTC": "2026-10-31T12:00:00"})
    mem = {"20": {"type": "CLIPGenericStatus", "state": {"status": 0, "lastupdated": "2026-10-31T11:00:00"}, "config": {"on": True}}}
    c = {"1": _rule(_ON + [{"address": "/sensors/20/state", "body": {"status": 1}}]),
         "2": _rule([{"address": "/lights/1/state", "body": {"on": False}}],
                    conds=[{"address": "/sensors/20/state/lastupdated", "operator": "ddx",
                            "value": "PT00:00:30"}])}
    with pytest.raises(ValueError, match="timer_horizon"):
        _diverges(w, {"1": _rule(_ON)}, c, c_sensors=mem)


def test_sim_observes_alert() -> None:
    w = _lw({"1": {"on": True}}, {"1": ["1"]})
    assert _diverges(w, {"1": _rule([{"address": "/groups/1/action", "body": {"alert": "select"}}])},
                     {"2": _rule([{"address": "/groups/1/action", "body": {"alert": "lselect"}}])})


def test_capacity_rejects_negative_reserve_before_compile(monkeypatch: Any) -> None:
    from dataclasses import replace
    import hue_bridge_ui.importer.cluster as module
    v = _tiny({"1": _rule(_ON)}, ["/rules/1", "/sensors/10"])
    v = replace(v, capabilities={**v.capabilities, "rules": {"available": 0}})
    calls: list[Any] = []
    real = module.compile_automation
    def compile_spy(*args: Any, **kwargs: Any) -> Any:
        calls.append(args)
        return real(*args, **kwargs)
    monkeypatch.setattr(module, "compile_automation", compile_spy)
    with pytest.raises(ImportCapacity):
        propose(v, clusters(v)[0], reserve=-1)
    assert not calls


# refuse what the engine does not model.
def _scene_world(effect_a: Any, effect_b: Any) -> dict[str, Any]:
    w = _lw({"1": {"on": False, "bri": 1}}, {"1": ["1"]})
    w["scenes"] = {"a": {"lights": ["1"], "lightstates": {"1": {"on": True, "bri": 100, "effect": effect_a}}},
                   "b": {"lights": ["1"], "lightstates": {"1": {"on": True, "bri": 100, "effect": effect_b}}}}
    return w


@pytest.mark.parametrize("field,value", [("effect", "colorloop"), ("alert", "select"), ("unknown", 1)])
def test_sim_refuses_unmodelled_scene_field(field: str, value: Any) -> None:
    # `effect: colorloop` vs `none` recalls simulate identically
    w = _scene_world("none", "none")
    for scene in w["scenes"].values():
        scene["lightstates"]["1"].pop("effect")
    w["scenes"]["b"]["lightstates"]["1"][field] = value
    o = {"1": _rule([{"address": "/groups/1/action", "body": {"scene": "a"}}])}
    c = {"2": _rule([{"address": "/groups/1/action", "body": {"scene": "b"}}])}
    with pytest.raises(ValueError, match=f"scene_field:{field}"):
        _diverges(w, o, c)


def test_sim_accepts_modelled_scene_fields() -> None:
    w = _lw({"1": {"on": False, "bri": 1}}, {"1": ["1"]})
    w["scenes"] = {"a": {"lights": ["1"], "lightstates": {"1": {"on": True, "bri": 100, "ct": 300,
                                                               "transitiontime": 4}}}}
    rules = {"1": _rule([{"address": "/groups/1/action", "body": {"scene": "a"}}])}
    assert not _diverges(w, rules, rules)


def test_sim_gesture_straddling_a_restriction_boundary() -> None:
    # a hold pressed at 06:59:59 and released after 07:00 enters the window mid-gesture
    w = _lw({"1": {"on": False}}, {})
    w["config"]["localtime"] = "2026-10-31T12:00:00"
    mem = {"20": {"type": "CLIPGenericStatus", "state": {"status": 0, "lastupdated": "none"}, "config": {"on": True}}}
    window = {"address": "/config/localtime", "operator": "in", "value": "T07:00:00/T13:00:00"}

    def ev(code: int) -> list[dict[str, Any]]:
        return [{**_BTN[0], "value": str(code)}, _BTN[1]]
    reset = _rule([{"address": "/sensors/20/state", "body": {"status": 0}}], conds=ev(1000))
    arm = _rule([{"address": "/sensors/20/state", "body": {"status": 1}}], [window], conds=ev(1000))
    on = [{"address": "/lights/1/state", "body": {"on": True}}]
    armed = {"address": "/sensors/20/state/status", "operator": "eq", "value": "1"}
    original = {"1": reset, "2": arm, "3": _rule(on, [window, armed], conds=ev(1003))}
    compiled = {"1": reset, "2": arm, "3": _rule(on, [window], conds=ev(1003))}
    r = diff(w, (original, mem), (compiled, mem), {"10": "switch"}, {"10": [1]}, max_len=1, mode_map={"20": "20"})
    assert r.divergent
    assert any(d.world["clock"].startswith("2026-1") and "06:59:5" in d.world["clock"] for d in r.divergent)


def test_sim_refuses_when_hold_cannot_straddle(monkeypatch: Any) -> None:
    import hue_bridge_ui.sim.diff as module
    monkeypatch.setattr(module, "_CLOCK_RESOLUTION", 10.0)  # a hold shorter than the clock's granularity
    w = _lw({"1": {"on": False}}, {"1": ["1"]})
    rules = {"1": _rule(_ON, [{"address": "/config/localtime", "operator": "in", "value": "T07:00:00/T13:00:00"}])}
    with pytest.raises(ValueError, match="boundary_gesture"):
        _diverges(w, rules, rules)


# the structural subset.
@pytest.mark.parametrize("transition", [0, 10])
def test_sim_observes_effective_transition(transition: int) -> None:
    w = _lw({"1": {"on": True, "bri": 100}}, {})
    action = {"address": "/lights/1/state", "body": {"bri": 30}}
    other = {**action, "body": {"bri": 30, "transitiontime": transition}}
    assert _diverges(w, {"1": _rule([action])}, {"2": _rule([other])})


def test_transition_is_part_of_commuting_state_write() -> None:
    from hue_bridge_ui.importer.cluster import _commute, _writes
    view = _tiny({}, [])
    def writes(body: dict[str, Any]) -> list[frozenset[tuple[str, str]]]:
        return _writes(view, _rule([{"address": "/lights/1/state", "body": body}]))["/lights/1"]
    a = writes({"bri": 30})
    assert not _commute(a, writes({"bri": 30, "transitiontime": 10}))
    assert _commute(a, writes({"bri": 30, "transitiontime": 4}))
    assert _commute(a, writes({"ct": 300, "transitiontime": 10}))


@pytest.mark.parametrize("side", ["original", "compiled"])
@pytest.mark.parametrize("where", ["scene", "action"])
def test_sim_refuses_any_effect(side: str, where: str) -> None:
    w = _lw({"1": {"on": True, "effect": "colorloop"}}, {"1": ["1"]})
    action = {"address": "/lights/1/state", "body": {"effect": "none"}}
    if where == "scene":
        w["scenes"] = {"s": {"lights": ["1"], "lightstates": {"1": {"on": True, "effect": "none"}}}}
        action = {"address": "/groups/1/action", "body": {"scene": "s"}}
    rules = {"1": _rule([action])}
    with pytest.raises(ValueError, match="unsupported:.*effect"):
        _diverges(w, rules if side == "original" else {}, rules if side == "compiled" else {})


# a snapshot carries no per-attribute change history, so a cluster is
# certifiable only from a quiescent origin; every timer starts spent and restarts only from gestures.
def _quiet_world(stamps: dict[str, str], on: bool = True) -> dict[str, Any]:
    w = _lw({"1": {"on": on}}, {})
    w["config"].update({"localtime": "2026-10-31T12:00:00", "UTC": "2026-10-31T12:00:00"})
    for sid, stamp in stamps.items():
        w["sensors"][sid] = {"type": "CLIPGenericStatus", "state": {"status": 1, "lastupdated": stamp},
                             "config": {"on": True}}
    return w


def test_sim_expired_snapshot_one_shot_does_not_replay() -> None:
    # the 2 s one-shot expired 10 s before the snapshot; replaying it at t0 turns the light off
    # in both programs and hides that only the original turns it off on the press
    off = [{"address": "/lights/1/state", "body": {"on": False}}]
    timer = _rule(off, conds=[{"address": "/sensors/20/state/lastupdated", "operator": "ddx", "value": "PT00:00:02"}])
    press = _rule(off, conds=[{"address": "/sensors/10/state/buttonevent", "operator": "eq", "value": "1000"},
                              _BTN[1]])
    w = _quiet_world({"20": "2026-10-31T11:59:50"})
    assert _diverges(w, {"t": timer, "p": press, "r": _rule(off)}, {"t": timer, "r": _rule(off)})


def test_sim_refuses_snapshot_timer_in_flight() -> None:
    # sensor 20 changed 2 s before the snapshot and a 6 s timer reads it: its remaining
    # deadline is unknowable from a snapshot, so the cluster is not certifiable
    on = _rule([{"address": "/lights/1/state", "body": {"on": True}}])
    late = _rule([{"address": "/lights/1/state", "body": {"on": False}}],
                 [{"address": "/config/localtime", "operator": "in", "value": "T07:00:00/T07:00:00"}],
                 conds=[{"address": "/sensors/20/state/lastupdated", "operator": "ddx", "value": "PT00:00:06"}])
    with pytest.raises(ValueError, match="timer_in_flight:20"):
        _diverges(_quiet_world({"20": "2026-10-31T11:59:58"}), {"1": on}, {"1": on, "2": late})


def test_sim_snapshot_lastupdated_is_not_a_change_time() -> None:
    # lastupdated also bumps on a same-value write, so it never seeds an attribute's change time
    from hue_bridge_ui.sim.rules import Sim

    def stable(sid: str) -> dict[str, Any]:
        return _rule([{"address": "/lights/1/state", "body": {"on": True}}],
                     [{"address": f"/sensors/{sid}/state/status", "operator": "stable", "value": "PT00:00:03"}])
    recent = _quiet_world({"20": "2026-10-31T11:59:59", "21": "2026-10-31T11:59:59"}, on=False)
    with pytest.raises(ValueError, match="timer_in_flight:20"):
        _diverges(recent, {"1": stable("20")}, {"1": stable("21")})
    quiet = _quiet_world({"20": "2026-10-31T11:00:00", "21": "2026-10-31T11:50:00"}, on=False)
    sim = Sim({**json.loads(json.dumps(quiet)), "rules": {"1": stable("20"), "2": stable("21")}})
    assert sim.changed_at[("sensors", "20", "status")] == sim.changed_at[("sensors", "21", "status")]
    assert sim.changed_at[("sensors", "20", "status")] < -3
    assert not _diverges(quiet, {"1": stable("20")}, {"1": stable("21")})


@pytest.mark.parametrize("stamp", [None, "none"])
def test_sim_refuses_unknown_initial_timer_origin(stamp: Any) -> None:
    w = _lw({"1": {"on": False}}, {})
    state = {"status": 1, **({"lastupdated": stamp} if stamp is not None else {})}
    w["sensors"]["20"] = {"type": "CLIPGenericStatus", "state": state}
    rule = _rule([{"address": "/lights/1/state", "body": {"on": True}}],
                 conds=[{"address": "/sensors/20/state/status", "operator": "ddx", "value": "PT00:00:02"}])
    with pytest.raises(ValueError, match="timer_origin"):
        _diverges(w, {"1": rule}, {})


def test_sim_samples_inclusive_window_exit() -> None:
    from hue_bridge_ui.sim.diff import _clocks, alphabet
    w = _lw({}, {})
    w["config"]["localtime"] = "2026-10-31T12:00:00"
    rules = {"1": _rule([], [{"address": "/config/localtime", "operator": "in", "value": "T07:00:00/T13:00:00"}])}
    clocks = _clocks(w, rules, gestures=alphabet({"10": "switch"}, {"10": [1]}))
    # Effective exit is 13:00:01; sample starts so both short and hold straddle it.
    assert "2026-10-31T13:00:00.000000" in clocks
    assert "2026-10-31T12:59:58.900000" in clocks


@pytest.mark.parametrize("construct", ["action", "operator", "resource", "sensor", "timer"])
@pytest.mark.parametrize("side", ["original", "compiled"])
def test_sim_ingest_refuses_unsupported_subset(construct: str, side: str) -> None:
    w = _lw({"1": {"on": True}}, {})
    rule = json.loads(json.dumps(_rule([{"address": "/lights/1/state", "body": {"on": True}}])))
    if construct == "action":
        rule["actions"][0]["body"]["unknown"] = 1
    elif construct == "operator":
        rule["conditions"][0]["operator"] = "not in"
    elif construct == "resource":
        rule["actions"][0]["address"] = "/schedules/1"
    elif construct == "sensor":
        w["sensors"]["10"]["type"] = "MysterySwitch"
    else:
        rule["conditions"][1] = {"address": "/sensors/10/state/lastupdated", "operator": "ddx", "value": "PT2S"}
    with pytest.raises(ValueError, match="unsupported:"):
        _diverges(w, {"1": rule} if side == "original" else {}, {"1": rule} if side == "compiled" else {})


def test_sim_supported_declaration_matches_engine() -> None:
    import ast
    import inspect
    import textwrap
    from hue_bridge_ui.sim import supported
    from hue_bridge_ui.sim.rules import RuleEngine
    # Enumerate the actual light-action branches, not a second copy of their key list.
    tree = ast.parse(textwrap.dedent(inspect.getsource(RuleEngine._set_light)))
    modelled: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Compare) and isinstance(node.left, ast.Constant) and isinstance(node.left.value, str):
            if any(isinstance(c, ast.Name) and c.id == "body" for c in node.comparators):
                modelled.add(node.left.value)
        if isinstance(node, ast.For) and isinstance(node.iter, ast.Tuple):
            modelled.update(x.value for x in node.iter.elts if isinstance(x, ast.Constant) and isinstance(x.value, str))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and isinstance(node.func.value, ast.Name):
            if node.func.value.id == "body" and node.func.attr == "get":
                modelled.update(x.value for x in node.args[:1] if isinstance(x, ast.Constant) and isinstance(x.value, str))
    assert supported.LIGHT_ACTION_KEYS == modelled
    assert supported.SCENE_LIGHTSTATE_KEYS == modelled - {"alert", "bri_inc", "ct_inc"}
    assert supported.OBSERVED_LIGHT_KEYS == (modelled - {"transitiontime", "bri_inc", "ct_inc"}) | {"colormode", "transitions"}
    cond_tree = ast.parse(textwrap.dedent(inspect.getsource(RuleEngine._cond)))
    operators = {c.value for n in ast.walk(cond_tree) if isinstance(n, ast.Compare)
                 and isinstance(n.left, ast.Name) and n.left.id == "op"
                 for c in n.comparators if isinstance(c, ast.Constant)}
    assert supported.CONDITION_OPERATORS == operators
    assert supported.RESOURCE_CLASSES == {"lights", "groups", "scenes", "sensors", "config"}
    assert set(supported.SENSOR_FIELDS) == {"ZLLSwitch", "ZLLRelativeRotary", "CLIPGenericStatus",
                                           "CLIPGenericFlag", "CLIPLightLevel", "CLIPPresence"}
    assert supported.NO_NATIVE_HOLD == {"ZGPSwitch"} and not supported.NO_NATIVE_HOLD & set(supported.SENSOR_FIELDS)
    assert supported.TIMER_FORM == r"PT\d{2}:\d{2}:\d{2}"


# timers, windows and guard worlds inside the declared subset.
_DDX3 = [{"address": "/sensors/20/state/status", "operator": "ddx", "value": "PT00:00:03"}]


def test_sim_normalises_sensor_utc_against_bridge_local_clock() -> None:
    # a UTC+02 bridge; sensor 20 changed at this instant (UTC), so its 3 s timer is in flight
    # (aged against local time it would read two hours old and certify)
    w = _lw({"1": {"on": False}}, {})
    w["config"].update({"localtime": "2026-11-04T14:00:00", "UTC": "2026-11-04T12:00:00"})
    w["sensors"]["20"] = {"type": "CLIPGenericStatus", "state": {"status": 1, "lastupdated": "2026-11-04T12:00:00"}}
    rule = _rule([{"address": "/lights/1/state", "body": {"on": True}}], conds=_DDX3)
    with pytest.raises(ValueError, match="timer_in_flight:20"):
        _diverges(w, {"1": rule}, {})


@pytest.mark.parametrize("config", [{}, {"localtime": "2026-11-04T14:00:00"}, {"UTC": "2026-11-04T12:00:00"}])
def test_sim_refuses_timer_without_bridge_clock_pair(config: dict[str, Any]) -> None:
    w = _lw({"1": {"on": False}}, {})
    w["config"] = dict(config)
    w["sensors"]["20"] = {"type": "CLIPGenericStatus", "state": {"status": 1, "lastupdated": "2026-11-04T12:00:00"}}
    rule = _rule([{"address": "/lights/1/state", "body": {"on": True}}], conds=_DDX3)
    with pytest.raises(ValueError, match="clock_tz"):
        _diverges(w, {"1": rule}, {})


def test_sim_keeps_exhaustive_guard_worlds_beside_action_targets() -> None:
    # groups [1,2] [2,3] [3,4] are all mixed only for alternating power; light 5 is an action target
    w = _lw({str(i): {"on": False} for i in range(1, 6)}, {"1": ["1", "2"], "2": ["2", "3"], "3": ["3", "4"]})
    on5 = _rule([{"address": "/lights/5/state", "body": {"on": True}}])
    mixed = [{"address": f"/groups/{g}/state/{k}", "operator": "eq", "value": v}
             for g in ("1", "2", "3") for k, v in (("any_on", "true"), ("all_on", "false"))]
    off5 = _rule([{"address": "/lights/5/state", "body": {"on": False}}], mixed)
    r = diff(w, ({"1": on5}, {}), ({"1": on5, "2": off5}, {}), {"10": "switch"}, {"10": [1]}, max_len=1)
    assert any(d.world.get("l1") is True and d.world.get("l2") is False and d.world.get("l3") is True
               and d.world.get("l4") is False for d in r.divergent)


def test_sim_refuses_when_action_axis_exceeds_world_bound() -> None:
    w = _lw({str(i): {"on": False} for i in range(1, 12)}, {"1": ["1"]})
    acts = [{"address": f"/lights/{i}/state", "body": {"on": True}} for i in range(2, 12)]
    rules = {"1": _rule(acts, [{"address": "/groups/1/state/any_on", "operator": "eq", "value": "true"}])}
    with pytest.raises(ValueError, match="world_bound"):
        _diverges(w, rules, rules)


def _timer_window_world() -> dict[str, Any]:
    w = _lw({"1": {"on": False}}, {})
    w["config"].update({"localtime": "2026-10-31T12:00:00", "UTC": "2026-10-31T12:00:00"})
    w["sensors"]["10"] = {**_SW_10, "state": {"buttonevent": 1000, "lastupdated": "2026-10-31T11:00:00"}}
    return w


def test_sim_samples_timer_relative_window_edges() -> None:
    # a six-second timer started just before 07:00 fires inside a one-second window
    on = _rule([{"address": "/lights/1/state", "body": {"on": True}}])
    late_off = _rule([{"address": "/lights/1/state", "body": {"on": False}}],
                     [{"address": "/config/localtime", "operator": "in", "value": "T07:00:00/T07:00:01"}],
                     conds=[_BTN[0], {"address": "/sensors/10/state/lastupdated", "operator": "ddx",
                                      "value": "PT00:00:06"}])
    assert _diverges(_timer_window_world(), {"1": on}, {"1": on, "2": late_off})


def test_sim_refuses_timer_window_beyond_horizon() -> None:
    on = _rule([{"address": "/lights/1/state", "body": {"on": True}}])
    late_off = _rule([{"address": "/lights/1/state", "body": {"on": False}}],
                     [{"address": "/config/localtime", "operator": "in", "value": "T07:00:00/T07:00:01"}],
                     conds=[_BTN[0], {"address": "/sensors/10/state/lastupdated", "operator": "ddx",
                                      "value": "PT00:00:30"}])
    with pytest.raises(ValueError, match="timer_window"):
        _diverges(_timer_window_world(), {"1": on}, {"1": on, "2": late_off})


# refuse timed config conditions, per-program quiescence, chained timers.
def test_sim_refuses_timed_config_condition() -> None:
    # state.lastupdated says nothing about a config change, so a config timer's origin is unknown
    w = _quiet_world({"20": "2026-10-31T10:00:00"}, on=False)
    rule = _rule([{"address": "/lights/1/state", "body": {"on": True}}],
                 conds=[{"address": "/sensors/20/config/on", "operator": "ddx", "value": "PT00:00:02"}])
    with pytest.raises(ValueError, match="timer_origin:config"):
        _diverges(w, {"1": rule}, {})


def test_quiescence_takes_most_recent_stamp_of_a_shared_sensor() -> None:
    # the compiled side's old stamp must not overwrite the original's in-flight one
    from hue_bridge_ui.sim.supported import quiescent
    w = {"config": {"localtime": "2026-11-04T12:00:00", "UTC": "2026-11-04T12:00:00"}, "sensors": {}}
    rule = {"conditions": [{"address": "/sensors/1/state/status", "operator": "ddx", "value": "PT00:00:05"}]}

    def sensor(stamp: str) -> dict[str, Any]:
        return {"1": {"type": "CLIPGenericStatus", "state": {"status": 1, "lastupdated": stamp}}}
    with pytest.raises(ValueError, match="timer_in_flight:1"):
        quiescent(w, ({"1": rule}, sensor("2026-11-04T11:59:59")), ({"1": rule}, sensor("2026-11-04T11:00:00")))
    with pytest.raises(ValueError, match="timer_in_flight:1"):
        quiescent(w, ({"1": rule}, sensor("2026-11-04T11:00:00")), ({"1": rule}, sensor("2026-11-04T11:59:59")))
    quiescent(w, ({"1": rule}, sensor("2026-11-04T11:00:00")), ({"1": rule}, sensor("2026-11-04T11:00:00")))


def test_sim_refuses_chained_timers() -> None:
    # ddx on 20 writes 21, whose ddx turns the light off inside a one-second window
    w = _quiet_world({"20": "2026-10-31T11:00:00", "21": "2026-10-31T11:00:00"}, on=False)
    for sid in ("20", "21"):
        w["sensors"][sid]["state"]["status"] = 0
    on = _rule([{"address": "/lights/1/state", "body": {"on": True}}])
    on_mark = _rule([{"address": "/lights/1/state", "body": {"on": True}},
                     {"address": "/sensors/20/state", "body": {"status": 1}}])
    hop = _rule([{"address": "/sensors/21/state", "body": {"status": 1}}],
                conds=[{"address": "/sensors/20/state/status", "operator": "ddx", "value": "PT00:00:03"}])
    late_off = _rule([{"address": "/lights/1/state", "body": {"on": False}}],
                     [{"address": "/config/localtime", "operator": "in", "value": "T07:00:00/T07:00:00"}],
                     conds=[{"address": "/sensors/21/state/status", "operator": "ddx", "value": "PT00:00:03"}])
    with pytest.raises(ValueError, match="timer_chain"):
        _diverges(w, {"1": on}, {"1": on_mark, "2": hop, "3": late_off})


@pytest.mark.parametrize("via", ["sensor", "light"])
def test_sim_refuses_chained_timers_through_an_untimed_relay(via: str) -> None:
    # ddx on 20 writes X, an untimed rule on X writes 21, whose ddx is the late timer;
    # the cascade fires in the same instant, so the chain is as cumulative as a direct one
    w = _quiet_world({sid: "2026-10-31T11:00:00" for sid in ("20", "21", "22")}, on=False)
    w["lights"]["2"] = {"state": {"on": False}}
    for sid in ("20", "21", "22"):
        w["sensors"][sid]["state"]["status"] = 0
    on = _rule([{"address": "/lights/1/state", "body": {"on": True}}])
    on_mark = _rule([{"address": "/lights/1/state", "body": {"on": True}},
                     {"address": "/sensors/20/state", "body": {"status": 1}}])
    x_write, x_read = ((("/sensors/22/state", {"status": 1}), "/sensors/22/state/status") if via == "sensor"
                       else (("/lights/2/state", {"on": True}), "/lights/2/state/on"))
    hop = _rule([{"address": x_write[0], "body": x_write[1]}],
                conds=[{"address": "/sensors/20/state/status", "operator": "ddx", "value": "PT00:00:03"}])
    relay = _rule([{"address": "/sensors/21/state", "body": {"status": 1}}],
                  conds=[{"address": x_read, "operator": "dx"}])
    late_off = _rule([{"address": "/lights/1/state", "body": {"on": False}}],
                     [{"address": "/config/localtime", "operator": "in", "value": "T07:00:00/T07:00:00"}],
                     conds=[{"address": "/sensors/21/state/status", "operator": "ddx", "value": "PT00:00:03"}])
    with pytest.raises(ValueError, match="timer_chain"):
        _diverges(w, {"1": on}, {"1": on_mark, "2": hop, "3": relay, "4": late_off})


def test_sim_timed_rule_writing_an_untimed_sensor_is_not_a_chain() -> None:
    # control: the closure refuses only when it reaches a timed sensor
    w = _quiet_world({"20": "2026-10-31T11:00:00", "22": "2026-10-31T11:00:00"}, on=False)
    hop = _rule([{"address": "/sensors/22/state", "body": {"status": 2}}],
                conds=[{"address": "/sensors/20/state/status", "operator": "ddx", "value": "PT00:00:03"}])
    _diverges(w, {"1": hop}, {"1": hop})


def test_observe_is_key_order_independent() -> None:
    # the transitions dict compares by content, not insertion order
    from hue_bridge_ui.sim.diff import _observe
    from hue_bridge_ui.sim.rules import Sim
    w = _lw({"1": {"on": True}}, {})
    a, b = Sim(json.loads(json.dumps(w))), Sim(json.loads(json.dumps(w)))
    a.dump["lights"]["1"]["state"]["transitions"] = {"bri": 4, "on": 0}
    b.dump["lights"]["1"]["state"]["transitions"] = {"on": 0, "bri": 4}
    assert _observe(a) == _observe(b)


# two engine fixes, four refusals that narrow the subset.
def test_sim_rule_with_two_timers_expiring_together_fires() -> None:
    # a release writes buttonevent and lastupdated in one event, so both 2 s delays expire at
    # the same instant; judged one at a time the other ddx read false and the rule never fired
    two = [{"address": "/sensors/10/state/buttonevent", "operator": "ddx", "value": "PT00:00:02"},
           {"address": "/sensors/10/state/lastupdated", "operator": "ddx", "value": "PT00:00:02"}]
    on = _rule([{"address": "/lights/1/state", "body": {"on": True}}], conds=two)
    assert _diverges(_timer_window_world(), {"1": on}, {})


def test_sim_off_light_drops_only_brightness_and_colour() -> None:
    # error 201 is per attribute; the alert in the same body still applies
    from hue_bridge_ui.sim.rules import Sim
    sim = Sim({"lights": {"1": {"state": {"on": False, "bri": 5, "alert": "none"}}}})
    sim._apply("/lights/1/state", {"bri": 100, "ct": 300, "alert": "select"})
    st = sim.dump["lights"]["1"]["state"]
    assert (st["alert"], st["bri"], "ct" in st, "transitions" in st) == ("select", 5, False, False)


def test_sim_refuses_a_switch_without_native_hold() -> None:
    # a Tap / Friends-of-Hue switch reports no x001/x003, so a hold is never traced
    w = _lw({"1": {"on": False}}, {})
    w["sensors"]["10"] = {**_SW_10, "type": "ZGPSwitch", "modelid": "ZGPSWITCH"}
    on = _rule([{"address": "/lights/1/state", "body": {"on": True}}],
               conds=[{"address": "/sensors/10/state/buttonevent", "operator": "eq", "value": "34"}, _BTN[1]])
    with pytest.raises(ValueError, match="unsupported:switch_type:ZGPSwitch"):
        _diverges(w, {"1": on}, {"1": on})


def test_sim_refuses_a_bound_switch_without_native_hold() -> None:
    # any cluster touching one: a Tap bound as an input refuses even when no condition names it
    w = _lw({"1": {"on": False}}, {})
    w["sensors"]["12"] = {**_SW_10, "type": "ZGPSwitch", "modelid": "ZGPSWITCH"}
    on = _rule([{"address": "/lights/1/state", "body": {"on": True}}])
    with pytest.raises(ValueError, match="unsupported:switch_type:ZGPSwitch"):
        diff(w, ({"1": on}, {}), ({"1": on}, {}), {"10": "switch", "12": "tap"}, {"10": [1], "12": [1]}, max_len=1)


def test_sim_refuses_guard_worlds_past_the_exhaustive_bound() -> None:
    # five guard lights would be sampled, not enumerated
    w = _lw({str(i): {"on": False} for i in range(1, 6)}, {"1": [str(i) for i in range(1, 6)]})
    rule = _rule([{"address": "/lights/1/state", "body": {"on": True}}],
                 [{"address": "/groups/1/state/all_on", "operator": "eq", "value": "false"}])
    with pytest.raises(ValueError, match="world_bound"):
        _diverges(w, {"1": rule}, {"1": rule})


def test_sim_refuses_scene_recall_with_another_key() -> None:
    # a scene recall with a transitiontime override is refused at ingest, before any run
    w = _lw({"1": {"on": False}}, {"1": ["1"]})
    w["scenes"]["s"] = {"lights": ["1"], "lightstates": {"1": {"on": True}}}
    rule = _rule([{"address": "/groups/1/action", "body": {"scene": "s", "transitiontime": 0}}])
    with pytest.raises(ValueError, match="action:scene_combination"):
        _diverges(w, {"1": rule}, {"1": rule})


# 1 DECOMPILER -------------------------------------------------------------------------------------------
_ON = [{"address": "/groups/1/action", "body": {"on": True}}]


def _refused(rules: dict[str, Any], sensors: dict[str, Any]) -> str:
    with pytest.raises(ImportUnsupported) as e:
        decompile(rules, sensors, automation_id="t", name="T")
    return e.value.construct


def test_decompile_refuses_a_delayed_rotary() -> None:
    r = {"1": _rule(_ON, conds=[{"address": "/sensors/1/state/lastupdated", "operator": "ddx", "value": "PT00:00:05"},
                                {"address": "/sensors/1/state/expectedrotation", "operator": "gt", "value": "0"}])}
    assert _refused(r, {"1": {"type": "ZLLRelativeRotary"}}) == "not_round_trippable:rotary_delay"


def test_decompile_refuses_a_hold_state_it_cannot_represent() -> None:
    def ev(code: int, op: str = "dx", v: str | None = None) -> list[dict[str, Any]]:
        lu: dict[str, Any] = {"address": "/sensors/10/state/lastupdated", "operator": op}
        if v is not None:
            lu["value"] = v
        return [{"address": "/sensors/10/state/buttonevent", "operator": "eq", "value": str(code)}, lu]
    rules = {"1": _rule([{"address": "/sensors/5/state", "body": {"status": 0}}], conds=ev(1000)),
             "2": _rule([{"address": "/sensors/5/state", "body": {"status": 1}}], conds=ev(1000, "ddx", "PT00:00:01")),
             "3": _rule(_ON, [{"address": "/sensors/5/state/status", "operator": "eq", "value": "2"}], conds=ev(1002))}
    sensors = {"10": _SW_10, "5": {"type": "CLIPGenericStatus", "state": {"status": 0}, "config": {"on": True}}}
    assert _refused(rules, sensors) == "not_round_trippable:hold_state"


def test_decompile_gate_keeps_other_conditions_on_the_gate_sensor() -> None:
    extra = [{"address": "/sensors/2/state/flag", "operator": "eq", "value": "true"},
             {"address": "/sensors/2/state/flag", "operator": "eq", "value": "false"}]
    sensors = {"10": _SW_10, "2": {"type": "CLIPGenericFlag", "state": {"flag": True}, "config": {"on": True}}}
    src = decompile({"1": _rule(_ON, extra)}, sensors, automation_id="t", name="T").source
    prog = src.programs[0]
    assert isinstance(prog, Behavior)
    assert sorted(r.flag for r in prog.restrictions if isinstance(r, FlagIs)) == [False, True]


def test_decompile_folds_only_adjacent_toggle_halves() -> None:
    rules = {"1": _rule([{"address": "/groups/1/action", "body": {"on": True}}],
                        [{"address": "/groups/1/state/any_on", "operator": "eq", "value": "false"}]),
             "2": _rule([{"address": "/groups/1/action", "body": {"on": True}}]),
             "3": _rule([{"address": "/groups/1/action", "body": {"on": False}}],
                        [{"address": "/groups/1/state/any_on", "operator": "eq", "value": "true"}])}
    src = decompile(rules, {"10": _SW_10}, automation_id="t", name="T").source
    assert not any(isinstance(a, Toggle) for p in src.programs if isinstance(p, Behavior) for a in p.actions)


def test_decompile_refuses_a_disabled_memory() -> None:
    sensors = {"10": _SW_10, "2": {"type": "CLIPGenericStatus", "state": {"status": None}, "config": {"on": False}}}
    r = {"1": _rule(_ON, [{"address": "/sensors/2/state/status", "operator": "eq", "value": "0"}])}
    assert _refused(r, sensors) == "not_round_trippable:disabled_memory"


# 3 CLUSTER CLOSURE --------------------------------------------------------------------------------------
_ICH = "key:ich"


def _tiny(rules: dict[str, Any], links: list[str], *, sensors_free: int = 100,
          extra_sensors: dict[str, Any] | None = None) -> BridgeView:
    res: dict[tuple[Class, str], Resource] = {}
    for i, b in {"1": {"on": False}, "2": {"on": False}}.items():
        res[(Class.lights, i)] = Resource(Class.lights, i, {"state": dict(b), "name": f"l{i}"})
    res[(Class.groups, "1")] = Resource(Class.groups, "1", {"lights": ["1"], "name": "g1", "type": "Room",
                                                            "state": {"any_on": False, "all_on": False}})
    for sid, b in {"10": _SW_10, **(extra_sensors or {})}.items():
        res[(Class.sensors, sid)] = Resource(Class.sensors, sid, dict(b))
    for rid, b in rules.items():
        res[(Class.rules, rid)] = Resource(Class.rules, rid, {"name": f"r{rid}", "owner": _ICH, **b})
    res[(Class.resourcelinks, "70")] = Resource(Class.resourcelinks, "70", {
        "name": "Tiny Dimmer", "classid": 10011, "description": "Resources of Tiny Dimmer", "links": links})
    res[(Class.config, "")] = Resource(Class.config, "", {"whitelist": {_ICH: {"name": "iConnectHue#iPhone"}}})
    caps = {"rules": {"available": 100, "conditions": {"available": 999}, "actions": {"available": 999}},
            "sensors": {"available": sensors_free}, "resourcelinks": {"available": 50}}
    return BridgeView("EC5EEDFFFEAF55DC", res, caps, frozenset({"key:web"}))


def _closure(v: BridgeView) -> str:
    with pytest.raises(ImportUnsupported) as e:
        propose(v, clusters(v)[0], reserve=0)
    return f"{e.value.construct}|{e.value.detail}"


def test_cluster_with_a_linked_schedule_refuses() -> None:
    v = _tiny({"1": _rule(_ON)}, ["/rules/1", "/sensors/10", "/schedules/4"])
    assert _closure(v) == "linked_schedule|/schedules/4"


# closure scope: one test per arm, plus the write-only control
_SW_11 = [{"address": "/sensors/11/state/buttonevent", "operator": "eq", "value": "1002"},
          {"address": "/sensors/11/state/lastupdated", "operator": "dx"}]
_ANY_ON = [{"address": "/groups/1/state/any_on", "operator": "eq", "value": "false"}]


def test_closure_a_outside_rule_on_the_same_trigger_refuses() -> None:
    off = _rule([{"address": "/lights/2/state", "body": {"on": False}}])  # same button, a light the cluster never touches
    v = _tiny({"1": _rule(_ON), "2": off}, ["/rules/1", "/sensors/10"])
    assert _closure(v) == ("outside_rule:same_trigger:2|/rules/2 triggers on /sensors/10, "
                           "which a cluster trigger reads")


def test_outside_rule_race_on_the_same_event_refuses() -> None:
    # exact repro: rules 1-6 occupied; cluster rule 5 turns group 1 on, unlinked enabled rule 6
    # turns it off on the identical switch-1 short release; neither uses memory; reserve=0
    off = _rule([{"address": "/groups/1/action", "body": {"on": False}}])
    filler = {str(i): _rule([{"address": "/lights/2/state", "body": {"on": True}}], conds=list(_SW_11))
              for i in range(1, 5)}
    v = _tiny({**filler, "5": _rule(_ON), "6": off}, ["/rules/5", "/sensors/10"], extra_sensors={"11": _SW_10})
    (c,) = [c for c in clusters(v) if "5" in c.rules]
    with pytest.raises(ImportUnsupported) as e:
        propose(v, c, reserve=0)
    assert e.value.construct == "outside_rule:same_trigger:6"


def test_closure_b_outside_rule_reading_what_the_cluster_writes_refuses() -> None:
    from hue_bridge_ui.importer.cluster import _closure as check, read_cluster

    reader = _rule(_ON, conds=list(_SW_11))
    v = _tiny({"1": _rule([{"address": "/sensors/11/state", "body": {"flag": True}}]), "2": reader},
              ["/rules/1", "/sensors/10"], extra_sensors={"11": _SW_10})
    c = clusters(v)[0]
    with pytest.raises(ImportUnsupported, match="outside_rule:reads_our_writes:2"):
        check(v, c, read_cluster(v, c, IMPORT_OWNER_LABELS_DEFAULT))


def test_closure_c_outside_rule_writing_what_the_cluster_reads_refuses() -> None:
    from hue_bridge_ui.importer.cluster import _closure as check, read_cluster

    writer = _rule([{"address": "/sensors/10/state", "body": {"buttonevent": 1002}}], conds=list(_SW_11))
    v = _tiny({"1": _rule(_ON), "2": writer}, ["/rules/1", "/sensors/10"])
    c = clusters(v)[0]
    with pytest.raises(ImportUnsupported, match="outside_rule:writes_our_reads:2"):
        check(v, c, read_cluster(v, c, IMPORT_OWNER_LABELS_DEFAULT))


@pytest.mark.parametrize("outside", ["reader", "writer"])
def test_closure_light_reader_or_guard_writer_refuses(outside: str) -> None:
    other = _rule([{"address": "/lights/1/state", "body": {"on": True}}],
                  _ANY_ON if outside == "reader" else [], conds=list(_SW_11))
    v = _tiny({"1": _rule(_ON, _ANY_ON), "2": other}, ["/rules/1", "/sensors/10"])
    if outside == "reader":
        assert _closure(v).startswith("outside_rule:same_trigger:2|")
    else:
        assert _closure(v).startswith("outside_light_writer:2:/lights/1|")


@pytest.mark.parametrize("implicit", [False, True])
def test_simultaneous_button_writer_of_cluster_guard_refuses(implicit: bool) -> None:
    # Two distinct button updates can arrive in one pass: r2 changes r1's light guard.
    outside = list(_SW_11[:1] if implicit else _SW_11)
    guard = [{"address": "/groups/1/state/any_on", "operator": "eq", "value": "true"}]
    v = _tiny({"1": _rule([{"address": "/lights/2/state", "body": {"on": True}}], guard),
               "2": _rule([{"address": "/lights/1/state", "body": {"on": False}}], conds=outside)},
              ["/rules/1", "/sensors/10"])
    from dataclasses import replace
    res = dict(v.resources)
    res[(Class.lights, "1")] = Resource(Class.lights, "1", {"state": {"on": True}, "name": "l1"})
    res[(Class.groups, "1")] = Resource(Class.groups, "1", {"lights": ["1"], "state": {"any_on": True}})
    v = replace(v, resources=res)
    assert _closure(v).startswith("outside_light_writer:2:/lights/1|")


def test_closed_cluster_is_allowed_without_timing_certificate() -> None:
    v = _tiny({"1": _rule(_ON)}, ["/rules/1", "/sensors/10"])
    p = propose(v, clusters(v)[0], reserve=0)
    assert p.diffed and p.diff.runs > 0
    assert "hop_depth" not in p.record()


def test_closure_c_outside_rule_writing_cluster_memory_keeps_shared_memory() -> None:
    mem = {"20": {"type": "CLIPGenericStatus", "state": {"status": 0}, "config": {"on": True}}}
    rules = {"1": _rule(_ON, [{"address": "/sensors/20/state/status", "operator": "eq", "value": "0"}]),
             "2": _rule([{"address": "/sensors/20/state", "body": {"status": 1}}], conds=list(_SW_11))}
    v = _tiny(rules, ["/rules/1", "/sensors/10", "/sensors/20"], extra_sensors=mem)
    # the pre-closure shared_memory scan (`refs`, read AND target refs) catches the writer first
    assert _closure(v).startswith("shared_memory|/rules/2 ")


@pytest.mark.parametrize("ours,body", [({"ct": 300}, {"bri": 100}), ({"on": True}, {"on": True})],
                         ids=["independent_attribute", "identical_value"])
def test_closure_commuting_write_only_overlap_is_allowed_and_shown(ours: dict[str, Any], body: dict[str, Any]) -> None:
    # control: commuting writes (independent attributes or identical values).
    # `on` vs `bri` is NOT the control: the bridge drops `bri` sent to an off light, so their order matters
    other = _rule([{"address": "/groups/1/action", "body": body}], conds=list(_SW_11))
    v = _tiny({"1": _rule([{"address": "/groups/1/action", "body": ours}]), "2": other}, ["/rules/1", "/sensors/10"])
    p = propose(v, clusters(v)[0], reserve=0)
    assert p.diffed
    assert [dict(x) for x in p.also_controlled_by] == [{"rule": "2", "name": "r2", "lights": ["1"]}]
    assert p.record()["also_controlled_by"] == [{"rule": "2", "name": "r2", "lights": ["1"]}]


def test_conflicting_write_only_overlap_group_action_refuses() -> None:
    # a same-pass outside writer of a non-commuting value; replacement ids decide the winner
    other = _rule([{"address": "/groups/1/action", "body": {"on": False}}], conds=list(_SW_11))
    v = _tiny({"1": _rule(_ON), "2": other}, ["/rules/1", "/sensors/10"])
    assert _closure(v).startswith("conflicting_write_overlap:2:/lights/1|")


@pytest.mark.parametrize("ours,addr,theirs", [
    ({"bri": 100}, "/lights/1/state", {"bri_inc": 10}),   # absolute vs relative brightness
    ({"xy": [0.3, 0.3]}, "/lights/1/state", {"ct": 300}),  # last colour write sets colormode
    ({"on": True}, "/lights/1/state", {"bri": 100}),       # bri on an off light is dropped by the bridge
    ({"on": True}, "/groups/1", {"lights": ["2"]}),        # membership vs group action
    ({"bri": 100}, "/groups/1", {"lights": ["2"]}),        # membership vs a non-`on` action (mutant membership-key)
], ids=["bri_vs_bri_inc", "xy_vs_ct", "on_vs_bri", "membership_vs_action", "membership_vs_bri_action"])
def test_attribute_names_alone_do_not_prove_commuting(ours: dict[str, Any], addr: str, theirs: dict[str, Any]) -> None:
    other = _rule([{"address": addr, "body": theirs}], conds=list(_SW_11))
    v = _tiny({"1": _rule([{"address": "/groups/1/action", "body": ours}]), "2": other}, ["/rules/1", "/sensors/10"])
    want = "/groups/1" if addr == "/groups/1" else "/lights/1"
    assert _closure(v).startswith(f"conflicting_write_overlap:2:{want}|")


def test_equal_multi_value_wildcard_writes_do_not_commute() -> None:
    # [on=true, on=false] vs [on=false, on=true] give one value set; order decides the state
    from hue_bridge_ui.importer.cluster import _commute

    on, off = frozenset({("on", "true")}), frozenset({("on", "false")})
    assert not _commute([on, off], [off, on])
    assert _commute([on], [on])  # control: one identical write still commutes
    assert not _commute([on, off], [on, off])  # conditional rules need not execute every action in the aggregate
    seq = [{"address": "/lights/1/state", "body": {"on": True}}, {"address": "/lights/1/state", "body": {"on": False}}]
    other = _rule(list(reversed(seq)), conds=list(_SW_11))
    v = _tiny({"1": _rule(seq), "2": other}, ["/rules/1", "/sensors/10"])
    assert _closure(v).startswith("conflicting_write_overlap:2:/lights/1|")


@pytest.mark.parametrize("reverse", [False, True])
def test_scene_and_direct_write_order_cannot_certify_overlap(reverse: bool) -> None:
    from dataclasses import replace
    from hue_bridge_ui.importer.cluster import _writes

    seq = [{"address": "/lights/1/state", "body": {"on": False}},
           {"address": "/groups/1/action", "body": {"scene": "s"}}]
    other = _rule(list(reversed(seq)) if reverse else seq, conds=list(_SW_11))
    v = _tiny({"1": _rule(seq), "2": other}, ["/rules/1", "/sensors/10", "/scenes/s"])
    res = dict(v.resources)
    res[(Class.scenes, "s")] = Resource(Class.scenes, "s", {"name": "s", "lights": ["1"], "owner": _ICH,
                                                            "lightstates": {"1": {"on": True}}})
    v = replace(v, resources=res)
    if reverse:
        assert _writes(v, _rule(seq))["/lights/1"] != _writes(v, other)["/lights/1"]
    assert _closure(v).startswith("conflicting_write_overlap:2:/lights/1|")


@pytest.mark.parametrize("body", [{"storelightstate": True}, {"name": "renamed"}], ids=["storelightstate", "any_body"])
def test_outside_writer_of_a_recalled_scene_refuses(body: dict[str, Any]) -> None:
    # an outside PUT /scenes/s changes what the cluster's recall of s does; never also_controlled_by
    from dataclasses import replace

    recall = _rule([{"address": "/groups/1/action", "body": {"scene": "s"}}])
    other = _rule([{"address": "/scenes/s", "body": body}], conds=list(_SW_11))
    v = _tiny({"1": recall, "2": other}, ["/rules/1", "/sensors/10", "/scenes/s"])
    res = dict(v.resources)
    res[(Class.scenes, "s")] = Resource(Class.scenes, "s", {"name": "s", "lights": ["1"], "owner": _ICH,
                                                            "lightstates": {"1": {"on": True}}})
    v = replace(v, resources=res)
    assert _closure(v).startswith("outside_scene_writer:2:/scenes/s|")


def test_conflicting_write_only_overlap_scene_member_refuses() -> None:
    # the cluster recalls scene s (members [1]) via group 0; the outside rule reads an
    # unrelated light (group 2 -> light 2) and turns scene member 1 off
    from dataclasses import replace

    recall = _rule([{"address": "/groups/0/action", "body": {"scene": "s"}}])
    other = _rule([{"address": "/lights/1/state", "body": {"on": False}}],
                  [{"address": "/groups/2/state/any_on", "operator": "eq", "value": "true"}], conds=list(_SW_11))
    v = _tiny({"1": recall, "2": other}, ["/rules/1", "/sensors/10", "/scenes/s"])
    res = dict(v.resources)
    res[(Class.scenes, "s")] = Resource(Class.scenes, "s", {"name": "s", "lights": ["1"], "owner": _ICH,
                                                            "lightstates": {"1": {"on": True}}})
    res[(Class.groups, "2")] = Resource(Class.groups, "2", {"lights": ["2"], "name": "g2", "type": "Room",
                                                            "state": {"any_on": True, "all_on": True}})
    res[(Class.groups, "0")] = Resource(Class.groups, "0", {"lights": ["1", "2"], "name": "all", "type": "LightGroup",
                                                            "state": {"any_on": True, "all_on": False}})
    res[(Class.lights, "2")] = Resource(Class.lights, "2", {"state": {"on": True}, "name": "l2"})
    v = replace(v, resources=res)
    assert _closure(v).startswith("conflicting_write_overlap:2:/lights/1|")


@pytest.mark.parametrize("group,refused", [("1", True), ("2", False)], ids=["guarded_empty_group", "unrelated"])
def test_membership_write_to_an_empty_guarded_group_refuses(group: str, refused: bool) -> None:
    # group 1 is EMPTY, so expanding membership finds no light; the direct address stays
    from dataclasses import replace

    guard = [{"address": "/groups/1/state/any_on", "operator": "eq", "value": "false"}]
    member = _rule([{"address": f"/groups/{group}", "body": {"lights": ["2"]}}], conds=list(_SW_11))
    v = _tiny({"1": _rule([{"address": "/lights/1/state", "body": {"on": True}}], guard), "2": member},
              ["/rules/1", "/sensors/10"])
    res = dict(v.resources)
    res[(Class.groups, "1")] = Resource(Class.groups, "1", {"lights": [], "name": "g1", "type": "Room",
                                                            "state": {"any_on": False, "all_on": False}})
    res[(Class.groups, "2")] = Resource(Class.groups, "2", {"lights": [], "name": "g2", "type": "Room",
                                                            "state": {"any_on": False, "all_on": False}})
    res[(Class.lights, "2")] = Resource(Class.lights, "2", {"state": {"on": True}, "name": "l2"})
    v = replace(v, resources=res)
    if refused:
        assert _closure(v).startswith("outside_light_writer:2:/groups/1|")
    else:
        assert propose(v, clusters(v)[0], reserve=0).diffed


def test_outside_reader_of_an_empty_group_the_cluster_acts_on_refuses() -> None:
    # the reader direction: the cluster acts on EMPTY group 1 (expands to no light), and an
    # outside rule reads group 1. (An imported cluster cannot write membership itself: read_cluster refuses
    # `/groups/N` with `shape`, so the direct group address is the only reader-side dependency left.)
    from dataclasses import replace

    from hue_bridge_ui.importer.cluster import _closure as check, read_cluster

    reader = _rule([{"address": "/lights/2/state", "body": {"on": True}}],
                   [{"address": "/groups/1/state/any_on", "operator": "eq", "value": "true"}], conds=list(_SW_11))
    v = _tiny({"1": _rule(_ON), "2": reader},
              ["/rules/1", "/sensors/10"])
    res = dict(v.resources)
    res[(Class.groups, "1")] = Resource(Class.groups, "1", {"lights": [], "name": "g1", "type": "Room",
                                                            "state": {"any_on": False, "all_on": False}})
    v = replace(v, resources=res)
    c = clusters(v)[0]
    with pytest.raises(ImportUnsupported, match="outside_light_reader:2"):
        check(v, c, read_cluster(v, c, IMPORT_OWNER_LABELS_DEFAULT))


@pytest.mark.parametrize("ip,name", [("192.0.2.201", "Mid Closet Dimmer"),
                                    ("192.0.2.193", "Cabin Dimmer")])
def test_real_light_overlap_is_unsupported(ip: str, name: str) -> None:
    """Outside readers refuse even when earlier diagnostics showed equal write depths."""
    v = baseline_view(ip)
    with pytest.raises(ImportUnsupported) as exc:
        propose(v, next(x for x in clusters(v) if x.name == name), reserve=0, run_diff=False)
    assert f"refused:{exc.value.construct}" == EXPECTED[(ip, name)]


@pytest.mark.parametrize("operator", ["dx", "eq"])
def test_outside_light_reader_refuses_even_at_equal_depth(operator: str) -> None:
    other = _rule(_ON, [{"address": "/groups/1/state/any_on", "operator": operator, "value": "true"}],
                  conds=list(_SW_11))
    v = _tiny({"1": _rule(_ON), "2": other}, ["/rules/1", "/sensors/10"])
    assert _closure(v).startswith("outside_light_reader:2|")


def test_eq_only_shared_input_is_not_independent() -> None:
    other = _rule([{"address": "/groups/1/action", "body": {"on": False}}], conds=[
        {"address": "/sensors/10/state/buttonevent", "operator": "eq", "value": "1002"}])
    v = _tiny({"1": _rule(_ON), "2": other}, ["/rules/1", "/sensors/10"])
    assert _closure(v).startswith("outside_rule:same_trigger:2|")


def test_scene_recall_footprint_uses_members_not_group_zero() -> None:
    from hue_bridge_ui.importer.cluster import _touched

    v = _tiny({"1": _rule(_ON)}, ["/rules/1", "/sensors/10"])
    resources = dict(v.resources)
    resources[(Class.scenes, "s")] = Resource(Class.scenes, "s", {"lights": ["1"]})
    v = BridgeView(v.bridge_id, resources, v.capabilities, v.our_key_tokens)
    _, lights = _touched(v, _rule([{"address": "/groups/0/action", "body": {"scene": "s"}}]), actions_only=True)
    assert lights == {"1"}


def test_unresolved_scene_footprint_refuses() -> None:
    other = _rule([{"address": "/groups/0/action", "body": {"scene": "missing"}}], conds=list(_SW_11))
    v = _tiny({"1": _rule(_ON), "2": other}, ["/rules/1", "/sensors/10"])
    assert _closure(v).startswith("unproven_dependencies|")


@pytest.mark.parametrize("missing", ["group", "members"])
def test_unresolved_group_footprint_refuses(missing: str) -> None:
    other = _rule([{"address": "/groups/2/action", "body": {"on": False}}], conds=list(_SW_11))
    v = _tiny({"1": _rule(_ON), "2": other}, ["/rules/1", "/sensors/10"])
    if missing == "members":
        from dataclasses import replace
        res = dict(v.resources)
        res[(Class.groups, "2")] = Resource(Class.groups, "2", {"name": "unknown"})
        v = replace(v, resources=res)
    assert _closure(v).startswith("unproven_dependencies|")


def test_capacity_retry_inflates_rules_only() -> None:
    mem = {"20": {"type": "CLIPGenericStatus", "state": {"status": 0}, "config": {"on": True}}}
    press = [{"address": "/sensors/10/state/buttonevent", "operator": "eq", "value": "2002"},
             {"address": "/sensors/10/state/lastupdated", "operator": "dx"}]
    rules = {"1": _rule([{"address": "/sensors/20/state", "body": {"status": 1}}], conds=press),
             "2": _rule(_ON, [{"address": "/sensors/20/state/status", "operator": "eq", "value": "1"}])}
    v = _tiny(rules, ["/rules/1", "/rules/2", "/sensors/10", "/sensors/20"], sensors_free=0, extra_sensors=mem)
    assert _closure(v).startswith("compile:CAPACITY|sensors:")
