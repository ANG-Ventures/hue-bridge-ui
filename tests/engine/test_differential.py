"""The engine vs the frozen oracle `tests/compiler/rulesim.py`, differentially.

Hypothesis (`derandomize=True`, `max_examples=2000`, `deadline=None`, no example database) generates
automation sources over the model and event scripts with waits. Each source is compiled once, installed on
a fresh `RuleBridge` and a fresh engine (same ids on both: planted stand-ins first, then the plan in order),
and the script runs on both on the same virtual timeline. After every step: fire order (time, rule id),
light 8, group 82 and every memory sensor value must be equal. Any divergence is red.

Engine-only behaviour is excluded by construction: no outages, the fake echoes equal the mirror,
and a `RuleLoop` raise in the oracle equals a `rule_loop` suppression in the engine.
"""

from __future__ import annotations

import json
import os
from typing import Any

from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

from hue_bridge_ui.backend import BridgeView, CompileError, ReceiptSnapshot
from hue_bridge_ui.backend.hue_v1_rules.compiler import compile_automation
from hue_bridge_ui.core.address import Class, Resource
from hue_bridge_ui.engine.api import handle
from hue_bridge_ui.engine.clock import VirtualClock
from hue_bridge_ui.engine.core import Engine, EngineConfig
from hue_bridge_ui.model.automation import (
    Automation, Behavior, Button, Cycle, Dark, DarkIs, Gesture, GroupIs, GroupPower, ModelError, Presence, PresenceIs,
    SetGroup,
    SetLight, SetVirtual, StepGroup, TimeWindow, Toggle, Virtual, VirtualIs, VirtualValue, Wait,
)
from hue_bridge_ui.writer.writer import subst_refs
from tests.compiler.rulesim import RuleBridge, RuleLoop
from tests.engine.fake_z2m import LIGHT8, FakeBroker, device
from tests._fixtures import HOUSE_TZ

EXAMPLES = 2000  # the gate; HUE_BRIDGE_UI_T3_EXAMPLES lowers it for a smoke run ONLY (never in the gate)
_SMOKE = int(os.environ.get("HUE_BRIDGE_UI_T3_EXAMPLES", "0"))
DIVERGENCES: list[str] = []  # read by the session summary line (`T3: N examples, 0 divergences`)
RUN = {"examples": 0, "compiled": 0}
_KEYS = ("on", "bri", "ct", "xy", "colormode")

# ------------------------------------------------------------------ the shared world
SW, PIR, LUX = "1", "2", "3"
STANDINS = {SW: {"type": "CLIPSwitch"}, PIR: {"type": "CLIPPresence"}, LUX: {"type": "CLIPLightLevel"}}


def _view() -> BridgeView:
    res = {(Class.lights, "8"): Resource(Class.lights, "8", {"name": "l8", "type": "Extended color light",
                                                             "state": {"on": False}}),
           (Class.groups, "82"): Resource(Class.groups, "82", {"name": "g82", "type": "Room", "lights": ["8"],
                                                               "state": {"any_on": False, "all_on": False}})}
    for sid, b in STANDINS.items():
        res[(Class.sensors, sid)] = Resource(Class.sensors, sid, {"name": f"s{sid}", "type": b["type"],
                                                                  "uniqueid": f"standin-{sid}", "owner": "key:canary"})
    caps = {"rules": {"available": 999, "conditions": {"available": 9999}, "actions": {"available": 9999}},
            "sensors": {"available": 999}, "resourcelinks": {"available": 999}}
    return BridgeView("02A1B2C3D4E5F601", res, caps, frozenset({"key:web"}), ReceiptSnapshot(),
                      "2026-10-31T12:00:00")


VIEW = _view()

# ------------------------------------------------------------------ strategies
_bri = st.integers(1, 254)
_ct = st.integers(153, 500)
light_fields = st.fixed_dictionaries({}, optional={
    "on": st.booleans(), "bri": _bri, "ct": _ct,
    "xy": st.tuples(st.sampled_from([0.2, 0.31, 0.45]), st.sampled_from([0.2, 0.33, 0.41]))})
action = st.one_of(
    light_fields.filter(bool).map(lambda f: SetGroup("82", transitiontime=0, **f)),  # type: ignore[arg-type]
    light_fields.filter(bool).map(lambda f: SetLight("8", transitiontime=0, **f)),  # type: ignore[arg-type]
    st.integers(-80, 80).filter(lambda x: x != 0).map(lambda d: StepGroup("82", bri_inc=d, transitiontime=0)),
    st.just(Toggle("82")),
    st.integers(0, 3).map(lambda v: SetVirtual("@v", v)),
)
actions = st.lists(action, min_size=1, max_size=3).flatmap(
    lambda acts: st.one_of(st.just(tuple(acts)),
                           st.integers(1, 3).map(lambda w: (acts[0], Wait(w), *acts[1:]) if len(acts) > 1 else
                                                 tuple(acts))))
trigger = st.one_of(
    st.builds(Button, st.just(SW), st.integers(1, 2),
              st.sampled_from([Gesture.short_release, Gesture.press, Gesture.hold, Gesture.long_release]),
              st.sampled_from([None, False])),
    st.builds(Presence, st.just(PIR), st.booleans(), st.sampled_from([0, 0, 2, 3])),
    st.builds(Dark, st.just(LUX), st.booleans()),
    st.builds(GroupPower, st.just("82"), st.booleans()),
    st.builds(VirtualValue, st.just("@v"), st.integers(0, 3), st.sampled_from([0, 0, 2])),
)
restriction = st.one_of(
    st.builds(TimeWindow, st.sampled_from(["11:50:00", "12:00:30", "23:00:00"]),
              st.sampled_from(["12:00:20", "12:30:00", "01:00:00"])),
    st.builds(GroupIs, st.just("82"), st.booleans()),
    st.builds(PresenceIs, st.just(PIR), st.booleans()),
    st.builds(DarkIs, st.just(LUX), st.booleans()),
    st.builds(VirtualIs, st.just("@v"), st.sampled_from(["eq", "gt", "lt"]), st.integers(0, 3)),
)
button = st.builds(Button, st.just(SW), st.integers(1, 2),
                   st.sampled_from([Gesture.short_release, Gesture.press, Gesture.hold, Gesture.long_release]),
                   st.sampled_from([None, False]))
step_actions = st.lists(action.filter(lambda a: not isinstance(a, Toggle)), min_size=1, max_size=2).map(tuple)


def _valid(build: Any) -> Any:
    """A model object, or None when the model refuses the combination (ModelError): filtered out."""
    def make(*a: Any) -> Any:
        try:
            return build(*a)
        except ModelError:
            return None
    return make


program = st.one_of(
    st.builds(_valid(Behavior), trigger, actions, st.lists(restriction, max_size=1).map(tuple)),
    st.builds(_valid(Cycle), button, st.lists(step_actions, min_size=2, max_size=3).map(tuple),
              st.lists(restriction, max_size=1).map(tuple)),
).filter(lambda p: p is not None)
sources = st.lists(program, min_size=1, max_size=3).map(
    _valid(lambda ps: Automation("t3", "differential", tuple(ps), virtuals=(Virtual("v", False, 0),)))
).filter(lambda a: a is not None)
# a press is press -> (wait) -> release, as a switch reports it; single codes cover native hold / repeats
press = st.tuples(st.sampled_from([1, 1, 2]), st.sampled_from([0.3, 0.3, 1.5, 2.5])).map(
    lambda bw: [("btn", bw[0] * 1000), ("wait", bw[1]), ("btn", bw[0] * 1000 + (2 if bw[1] < 1 else 3))])
step = st.one_of(
    press,
    st.sampled_from([1000, 1001, 1002, 1003, 2002]).map(lambda c: [("btn", c)]),
    st.booleans().map(lambda v: [("pir", v)]),
    st.sampled_from([0, 10000, 15999, 16000, 30000]).map(lambda v: [("lux", v)]),
    light_fields.filter(bool).map(lambda f: [("light", f)]),
    st.sampled_from([0.3, 1.0, 1.5, 2.5, 4.0]).map(lambda w: [("wait", w)]),
)
scripts = st.lists(step, min_size=2, max_size=8).map(lambda ss: [x for s in ss for x in s] + [("wait", 4.0)])


# ------------------------------------------------------------------ the two worlds
class Oracle:
    def __init__(self) -> None:
        dump: dict[str, Any] = {
            "config": {"whitelist": {}},
            "lights": {"8": {"name": "l8", "type": "Extended color light",
                             "state": {"on": False, "bri": 100, "ct": 366, "colormode": "ct"}}},
            "groups": {"82": {"name": "g82", "lights": ["8"], "type": "Room"}},
            "sensors": {}, "rules": {}, "scenes": {}, "schedules": {}, "resourcelinks": {},
            "_capabilities": {}}
        self.rb = RuleBridge(dump, "webkey", writable=True)
        self.loop = False

    def create(self, cls: str, body: dict[str, Any]) -> str:
        _, out = self.rb.v1_write("POST", f"/api/webkey/{cls}", body)
        return str(out[0]["success"]["id"])

    def plant(self, body: dict[str, Any]) -> str:
        return self.rb.add_sensor(body)

    def guard(self, fn: Any) -> None:
        try:
            fn()
        except RuleLoop:
            self.loop = True

    def stim(self, sid: str, state: dict[str, Any]) -> None:
        self.guard(lambda: self.rb.ext_set(sid, state))

    def light(self, body: dict[str, Any]) -> None:
        self.guard(lambda: self.rb.v1_write("PUT", "/api/webkey/lights/8/state", body))

    def wait(self, s: float) -> None:
        self.guard(lambda: self.rb.advance(s))

    def snap(self) -> dict[str, Any]:
        d = self.rb.dump
        return {"fired": [(round(t, 3), r) for t, r in self.rb.fired],
                "light": {k: d["lights"]["8"]["state"].get(k) for k in _KEYS},
                "group": {k: d["groups"]["82"].get("state", {}).get(k) for k in ("any_on", "all_on")},
                "mem": {sid: (s.get("state", {}).get("status"), s.get("state", {}).get("flag"),
                              s.get("config", {}).get("on"))
                        for sid, s in d["sensors"].items() if sid not in STANDINS}}


class Subject:
    def __init__(self) -> None:
        self.clock = VirtualClock(tz=HOUSE_TZ)
        self.zb = FakeBroker(devices=[device("l8", LIGHT8, "LCA003", "light")],
                             groups=[{"friendly_name": "g82", "id": 82, "members": [{"ieee_address": LIGHT8}]}])
        self.zb.now = self.clock.monotonic
        self.e = Engine(EngineConfig("02A1B2C3D4E5F601", enabled=True, light_ids={LIGHT8: "8"},
                                     group_ids={"82": "82"}), state_dir=None, clock=self.clock, transport=self.zb)
        _, self.web = self.e.keys.mint("hue_bridge_ui#web")
        _, self.canary = self.e.keys.mint("hue_bridge_ui#canary")
        self.e.connect()
        self.e.pump()
        assert self.e.gate() is None, self.e.gate()
        self.clock.now = 0.0  # the oracle's clock starts here too
        self.e._last_wall_mono = (self.clock.wall(), 0.0)

    def _req(self, user: str, method: str, path: str, body: Any) -> Any:
        _, out, _ = handle(self.e, method, f"/api/{user}{path}", body)
        self.e.pump()
        return out

    def create(self, cls: str, body: dict[str, Any]) -> str:
        out = self._req(self.web, "POST", f"/{cls}", body)
        return str(out[0]["success"]["id"])

    def plant(self, body: dict[str, Any]) -> str:
        out = self._req(self.canary, "POST", "/sensors", body)
        return str(out[0]["success"]["id"])

    def stim(self, sid: str, state: dict[str, Any]) -> None:
        out = self._req(self.canary, "PUT", f"/sensors/{sid}/state", state)
        assert "error" not in json.dumps(out), out

    def light(self, body: dict[str, Any]) -> None:
        self._req(self.web, "PUT", "/lights/8/state", body)

    def wait(self, s: float) -> None:
        self.e.advance(s)

    @property
    def loop(self) -> bool:
        return any(r["kind"] == "rule_loop" for r in self.e.fires.records)

    def snap(self) -> dict[str, Any]:
        r = self.e.res
        return {"fired": [(round(t, 3), rid) for t, rid in self.e.fired],
                "light": {k: r["lights"]["8"]["state"].get(k) for k in _KEYS},
                "group": {k: r["groups"]["82"].get("state", {}).get(k) for k in ("any_on", "all_on")},
                "mem": {sid: (s.get("state", {}).get("status"), s.get("state", {}).get("flag"),
                              s.get("config", {}).get("on"))
                        for sid, s in r["sensors"].items() if sid not in STANDINS}}


def install(world: Oracle | Subject, plan: Any) -> None:
    for sid, b in STANDINS.items():
        got = world.plant({"name": f"s{sid}", "type": b["type"], "modelid": "HueBridgeUIStandIn", "swversion": "1.0",
                           "manufacturername": "hue-bridge-ui-test", "uniqueid": f"standin-{sid}"})
        assert got == sid, (type(world).__name__, got, sid)
    refs: dict[str, str] = {}
    for op in plan.ops:
        body = subst_refs(dict(op.body), refs)
        refs[op.addr.id] = world.create(op.addr.cls.value, body)


def _norm(s: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = json.loads(json.dumps(s))
    xy = out["light"].get("xy")
    if isinstance(xy, list):
        out["light"]["xy"] = [round(float(v), 3) for v in xy]
    return out


def run_pair(src: Automation, script: list[tuple[str, Any]]) -> str | None:
    """None when the engine and the oracle agree at every step, else the first divergence."""
    try:
        plan = compile_automation(src, VIEW)
    except CompileError:
        return None
    o, s = Oracle(), Subject()
    install(o, plan)
    install(s, plan)
    for i, (kind, arg) in enumerate(script):
        for w in (o, s):
            if kind == "btn":
                w.stim(SW, {"buttonevent": arg})
            elif kind == "pir":
                w.stim(PIR, {"presence": arg})
            elif kind == "lux":
                w.stim(LUX, {"lightlevel": arg})
            elif kind == "light":
                w.light(dict(arg))
            else:
                w.wait(float(arg))
        if o.loop or s.loop:
            if o.loop != s.loop:
                return f"step {i} {kind}: RuleLoop oracle={o.loop} engine={s.loop}"
            return None  # equal: a raise in the oracle, a suppression in the engine
        a, b = _norm(o.snap()), _norm(s.snap())
        if a != b:
            return f"step {i} {kind} {arg}: oracle {a} != engine {b}"
    return None


@settings(max_examples=_SMOKE or EXAMPLES, derandomize=True, deadline=None, database=None,
          suppress_health_check=list(HealthCheck))
@given(sources, scripts)
def test_engine_matches_rulesim(src: Automation, script: list[tuple[str, Any]]) -> None:
    RUN["examples"] += 1
    try:
        compile_automation(src, VIEW)
        RUN["compiled"] += 1
    except CompileError:
        pass
    d = run_pair(src, script)
    if d is not None:
        DIVERGENCES.append(d)
    assert d is None, d


def test_differential_sees_a_planted_divergence(monkeypatch: Any) -> None:
    """The comparison can go red: a known program run with `dx` true on an unchanged attribute
    (the `dx` mutant) diverges from the oracle."""
    # a press restricted to presence: a later presence change re-evaluates the rule; only a true `dx` on the
    # (unchanged) button fires it
    src = Automation("p", "P", (Behavior(Button(SW, 1), (SetGroup("82", on=True, bri=77, transitiontime=0),),
                                         (PresenceIs(PIR, True),)),))
    script: list[tuple[str, Any]] = [("btn", 1002), ("pir", True), ("wait", 1.0)]
    assert run_pair(src, script) is None
    orig = Engine._cond

    def dx_always(self: Engine, c: Any, changed: Any, ddx_hit: bool) -> bool:
        if c.get("operator") == "dx":
            return True
        return orig(self, c, changed, ddx_hit)

    monkeypatch.setattr(Engine, "_cond", dx_always)
    assert run_pair(src, script) is not None
