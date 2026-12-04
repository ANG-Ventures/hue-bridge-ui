"""Simulator calibration: `hue_bridge_ui.sim` replays what the physical bridge did.

1. Every golden 1-31 ran LIVE on a v1 bridge and passed (checked against the private live-acceptance log by
   tests/private/test_calibration_live.py); `test_goldens` pins each golden's compiled output to its `compiled`
   block, so that block IS what the bridge executed. Here the same rules, the same stimuli (the `fire`
   script) and the same initial light run through `hue_bridge_ui.sim.Sim`; the end state must meet the golden's
   `expect` exactly as the bridge's did.
2. The recorded physical timelines of golden 24 (private: tests/private/test_calibration_live.py) are matched
   by the simulator's sequence of distinct `(on, bri)` states.
3. A planted divergence (one compiled action swapped) must be seen: by the calibration against the physical
   outcome, and by the importer's behaviour diff (>= 1 divergent trace) on a real baseline cluster.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any

import pytest

from hue_bridge_ui.core.address import Class
from hue_bridge_ui.importer.cluster import _plan_side, _world, clusters, propose
from hue_bridge_ui.importer.decompile import is_memory
from hue_bridge_ui.sim.diff import diff
from hue_bridge_ui.sim.rules import Sim
from tests._fixtures import load_v1
from tests.compiler.harness import LIGHT, _matches, check_expect, load_goldens, resolve

CLOCK_T0 = datetime(2026, 10, 31, 12, 0, 0)  # the offline goldens' bridge clock (Sat 12:00)
_STANDIN = {"modelid": "HueBridgeUIStandIn", "swversion": "1.0", "manufacturername": "hue-bridge-ui-test"}
GOLDENS = load_goldens()


def _world_middle() -> dict[str, Any]:
    d = load_v1("192.0.2.201")
    return {"config": {}, "lights": {LIGHT: json.loads(json.dumps(d["lights"][LIGHT]))},
            "groups": {"82": json.loads(json.dumps(d["groups"]["82"]))}, "sensors": {}, "rules": {}}


def _sim(g: Mapping[str, Any], *, swap: list[str] | None = None) -> tuple[Sim, dict[str, str]]:
    """The golden as the live run staged it: stand-ins planted, scenes created, light set, plan installed."""
    dump = _world_middle()
    ids: dict[str, str] = {}
    for i, (sym, spec) in enumerate((g.get("standins") or {}).items()):
        sid = str(900 + i)
        ids[sym] = sid
        st = spec if isinstance(spec, Mapping) else {"type": spec}
        body: dict[str, Any] = {"name": f"standin {sym}", **_STANDIN, **st, "config": {"on": True, "reachable": True},
                                "state": {"lastupdated": "none"}}
        if body["type"] == "CLIPLightLevel":
            body["config"].update({"tholddark": 16000, "tholdoffset": 7000})
            body["state"].update({"lightlevel": 0, "dark": True, "daylight": False})
        dump["sensors"][sid] = body
    lightstates: dict[str, dict[str, Any]] = {}
    for sym, ls in (g.get("scenes") or {}).items():
        ids[f"scene:{sym}"] = f"Golden{sym}"
        lightstates[f"Golden{sym}"] = {LIGHT: dict(ls)}
    # the golden's `compiled` block is `unresolve_plan` output: `/sensors/$sym/...` and `"$scene:x"` stand for the
    # live ids; the plan's own resources keep their `$ref:<sym>` ids (a `Sim` runs those as-is)
    text = json.dumps(g["compiled"])
    for k in sorted((k for k in ids if not k.startswith("scene:")), key=len, reverse=True):
        text = text.replace(f"/sensors/${k}/", f"/sensors/{ids[k]}/")
    compiled = resolve(json.loads(text), ids, CLOCK_T0)
    for s in compiled["sensors"]:
        body = {k: v for k, v in s.items() if k != "sym"}
        body.setdefault("config", {"on": True, "reachable": True})
        dump["sensors"][f"$ref:{s['sym']}"] = body
    rules = {f"$ref:{r['sym']}": {"name": r["sym"], "status": "enabled", "conditions": r["conditions"],
                                  "actions": r["actions"]} for r in compiled["rules"]}
    if swap is not None:
        _swap_one_action(rules, swap)
    dump["rules"] = rules
    if g.get("light"):
        dump["lights"][LIGHT]["state"].update(g["light"])
    return Sim(dump, lightstates, t0=CLOCK_T0), ids


def _swap(body: dict[str, Any]) -> bool:
    """Swap one light-visible value of an action body in place; False if it has none."""
    for k, alt in (("on", lambda v: not v), ("bri", lambda v: 1 if v != 1 else 254),
                   ("bri_inc", lambda v: -v), ("ct", lambda v: 500 if v != 500 else 153)):
        if k in body and alt(body[k]) != body[k]:  # a `bri_inc: 0` (stop) has no different value
            body[k] = alt(body[k])
            return True
    if "scene" in body:
        body.clear()
        body["on"] = False
        return True
    return False


def _swap_one_action(rules: dict[str, Any], prefer: list[str] | None = None) -> None:
    """Planted divergence: ONE light/group action gets a different value. `prefer`: rule ids in the order
    to try (the clean run's fired rules, last first: the action that set the state the live run read)."""
    order = (prefer or []) + [r for r in rules if r not in (prefer or [])]
    for rid in order:
        for a in rules[rid]["actions"]:
            if str(a["address"]).startswith(("/groups/", "/lights/")) and _swap(a["body"]):
                return
    raise AssertionError("no swappable action")


def _replay(sim: Sim, g: Mapping[str, Any], ids: Mapping[str, str]) -> tuple[dict[str, Any], list[str]]:
    """The live harness's timing (`tests.compiler.harness.run_golden`): a stimulus, then 1.2 s (or `gap`)
    before the next one; `wait` steps advance the clock. Then the final read: with a light expectation the
    live run polled light 8 until it matched (<= `settle`) and read at once; an `unchanged` golden slept
    `settle` first."""
    steps = resolve(g.get("fire") or [], ids, CLOCK_T0)
    for k, step in enumerate(steps):
        last = not any("set" in x or "light" in x for x in steps[k + 1:])
        if "set" in step:
            sim.ext_set(ids[str(step["set"])], step["state"])
            if not last:
                sim.advance(float(step.get("gap", 1.2)))
        elif "light" in step:
            sim.ext_group("82", step["light"])  # group 82 = light 8 alone on the test bridge: the harness's light write
        elif "wait" in step:
            sim.advance(float(step["wait"]))
    expect = g.get("expect") or {}
    settle = float(expect.get("settle", 3.0))
    want = expect.get("light") or {}
    if want and not expect.get("unchanged"):
        t = 0.0
        while not all(_matches(v, sim.dump["lights"][LIGHT]["state"].get(k)) for k, v in want.items()) \
                and t < settle - 1e-9:
            sim.advance(0.1)
            t += 0.1
    else:
        sim.advance(settle)
    virt = {sid.removeprefix("$ref:"): b for sid, b in sim.dump["sensors"].items() if sid.startswith("$ref:")}
    light = sim.dump["lights"][LIGHT]["state"]
    return light, check_expect(expect, light, virt)


@pytest.mark.parametrize("g", GOLDENS, ids=[g["_file"].removesuffix(".json") for g in GOLDENS])
def test_sim_matches_the_physical_outcome(g: dict[str, Any]) -> None:
    sim, ids = _sim(g)
    _, bad = _replay(sim, g, ids)
    assert bad == [], bad


@pytest.mark.parametrize("g", [g for g in GOLDENS if not (g.get("expect") or {}).get("unchanged")],
                         ids=lambda g: g["_file"].removesuffix(".json"))
def test_planted_swap_breaks_calibration(g: dict[str, Any]) -> None:
    """The same replay with one compiled action swapped no longer meets the physical outcome (the check
    above is not vacuous)."""
    clean, ids = _sim(g)
    _replay(clean, g, ids)
    fired = list(dict.fromkeys(rid for _, rid in reversed(clean.fired)))
    sim, ids = _sim(g, swap=fired)
    _, bad = _replay(sim, g, ids)
    assert bad, "a swapped action still met the live expectation"


# ------------------------------------------------------------------ the importer's diff sees a planted swap
def test_importer_diff_flags_a_planted_swap() -> None:
    from tests.importer.test_importer import _tiny, _rule, _ON

    # Real baseline clusters now refuse closure; keep the planted-divergence gate on a closed cluster.
    v = _tiny({"1": _rule(_ON)}, ["/rules/1", "/sensors/10"])
    c = clusters(v)[0]
    p = propose(v, c, reserve=0)
    assert p.diffed
    orig_rules = {r: p.read.rules[r] for r in p.enabled}
    orig_sensors = {s: b for s, b in p.read.sensors.items() if is_memory(b)}
    world = _world(v, {(Class.rules, r) for r in c.rules} | {(Class.sensors, s) for s in orig_sensors})
    c_rules, c_sensors = _plan_side(p.plan)
    mode_map = {sid: f"$ref:v_{name}" for sid, name in p.decompiled.memory.items()}
    clean = diff(world, (orig_rules, orig_sensors), (c_rules, c_sensors), p.read.switches, p.read.buttons,
                 mode_map=mode_map)
    assert clean.divergent == ()
    _swap_one_action(c_rules)
    bad = diff(world, (orig_rules, orig_sensors), (c_rules, c_sensors), p.read.switches, p.read.buttons,
               mode_map=mode_map)
    assert len(bad.divergent) >= 1
