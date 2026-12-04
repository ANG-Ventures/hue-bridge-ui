"""A live run (light 23 read 180 -> 110 x1 -> 173 x12 -> 60), answered offline to "can a compiled
sequence rule fire twice per cycle, or can any compiled action produce an intermediate bri?".

The rules are the ones that run installed (rules 128/130/131/132 on helper 152),
frozen here with the bridge ids replaced by the compiler's `$ref` ids and group 90 by the fixture group 82.
"""
from __future__ import annotations

import json
from typing import Any

from hue_bridge_ui.backend.hue_v1_rules.sequence import compile_sequence
from hue_bridge_ui.core.address import Class
from hue_bridge_ui.model.effects import effect_from_json
from tests.compiler.seqtools import switch
from tests.compiler.test_install import R, r  # noqa: F401

SPEC = {"kind": "sequence", "steps": [{"xy": [0.3, 0.3], "bri": 60}, {"xy": [0.5, 0.4], "bri": 180},
        {"xy": [0.2, 0.3], "bri": 110}], "dwell_s": 3, "target_group": "82", "fade_s": 1, "order": "sequence",
        "loop": True}

# Receipt rc_6d5e06c35977be0d post_images (rep 1), conditions + actions only, ids normalised.
_S = "/sensors/$ref:seq/state"
_G = "/groups/82/action"
REP1 = [
    {"conditions": [{"address": _S + "/status", "operator": "eq", "value": "1"},
                    {"address": _S + "/lastupdated", "operator": "dx"}],
     "actions": [{"address": _G, "body": {"bri": 60, "on": True, "transitiontime": 10, "xy": [0.3, 0.3]},
                  "method": "PUT"}]},
    {"conditions": [{"address": _S + "/status", "operator": "eq", "value": "1"},
                    {"address": _S + "/lastupdated", "operator": "ddx", "value": "PT00:00:03"}],
     "actions": [{"address": _G, "body": {"bri": 180, "on": True, "transitiontime": 10, "xy": [0.5, 0.4]},
                  "method": "PUT"}, {"address": _S, "body": {"status": 2}, "method": "PUT"}]},
    {"conditions": [{"address": _S + "/status", "operator": "eq", "value": "2"},
                    {"address": _S + "/lastupdated", "operator": "ddx", "value": "PT00:00:03"}],
     "actions": [{"address": _G, "body": {"bri": 110, "on": True, "transitiontime": 10, "xy": [0.2, 0.3]},
                  "method": "PUT"}, {"address": _S, "body": {"status": 3}, "method": "PUT"}]},
    {"conditions": [{"address": _S + "/status", "operator": "eq", "value": "3"},
                    {"address": _S + "/lastupdated", "operator": "ddx", "value": "PT00:00:03"}],
     "actions": [{"address": _S, "body": {"status": 1}, "method": "PUT"}]},
]


def _norm(rule: dict[str, Any]) -> dict[str, Any]:
    return json.loads(json.dumps({"conditions": rule["conditions"], "actions": rule["actions"]}, sort_keys=True))


def test_rep1_rules_are_what_the_compiler_emits(r: R) -> None:
    plan = compile_sequence("replay", "Replay", effect_from_json(SPEC), r.be.view(r.w.bridge_id))  # type: ignore[arg-type]
    # the compiler now appends one condition to every rule: the sequence's armed flag (that run predates it)
    armed = {"address": "/sensors/$ref:armed/state/flag", "operator": "eq", "value": "true"}
    assert [_norm(dict(o.body)) for o in plan.rules] == [
        _norm({**x, "conditions": [*x["conditions"], armed]}) for x in REP1]


def test_rep1_replay_one_fire_per_rule_per_cycle_and_endpoint_only_writes(r: R) -> None:
    plan = compile_sequence("replay", "Replay", effect_from_json(SPEC), r.be.view(r.w.bridge_id))  # type: ignore[arg-type]
    receipt = r.be.install(plan)
    rules = [o.addr.id for o in receipt.ops if o.addr.cls is Class.rules]
    writes: list[tuple[float, dict[str, Any]]] = []
    original = r.rb._set_light

    def spy(lid: str, body: Any) -> Any:
        if lid == "8":
            writes.append((r.rb.now, dict(body)))
        return original(lid, body)

    r.rb._set_light = spy  # type: ignore[method-assign]
    try:
        r.rb.fired.clear()
        t0 = r.rb.now
        switch(r.rb.ext_set, receipt, True)  # the product's start (rep 1 `sequence:state` rc_df986843d77d2177)
        cycles = 30  # rep 1's 78 s window is ~8.7 cycles; 30 covers it with margin
        r.rb.advance(cycles * 9.0 + 0.05)
        fired = [(round(t - t0, 6), rules.index(rid)) for t, rid in r.rb.fired if rid in rules]
        # (1) exactly r0 r1 r2 r3 per cycle, in that order, at 0/3/6/9 s: no rule ever fires twice in a cycle
        assert [i for _, i in fired] == [0, 1, 2, 3] * cycles + [0]
        # r3 -> r0 is one chain (r3 writes status 1, r0's dx fires at once); every other fire is one dwell later
        for (ta, ia), (tb, ib) in zip(fired, fired[1:]):
            assert abs((tb - ta) - (0.0 if (ia, ib) == (3, 0) else 3.0)) < 0.11, (ta, ia, tb, ib)
        per_rule = {rid: int(r.rb.dump["rules"][rid]["timestriggered"]) for rid in rules}
        assert per_rule == {rules[0]: cycles + 1, rules[1]: cycles, rules[2]: cycles, rules[3]: cycles}
        # (2) every light write is an absolute compiled endpoint: no bri_inc, no scene, no relative step
        assert not any({"bri_inc", "scene", "ct_inc"} & b.keys() for _, b in writes)
        assert {b["bri"] for _, b in writes} == {60, 180, 110}
        # (3) each write's fade (transitiontime, 1/10 s) ends before the next step's command: no transition
        # is still running when the next stage lands, so no stage can be caught mid-fade by its successor
        gaps = [b[0] - a[0] for a, b in zip(writes, writes[1:])]
        assert all(int(a[1]["transitiontime"]) / 10 < gap for a, gap in zip(writes, gaps)), (gaps, writes[:3])
        # (4) the light only ever holds an endpoint value
        assert [b["bri"] for _, b in writes] == [60, 180, 110] * cycles + [60]
    finally:
        r.rb._set_light = original  # type: ignore[method-assign]
        switch(r.rb.ext_set, receipt, False)
        r.be.uninstall(receipt)


def test_each_helper_status_arms_exactly_one_light_writing_rule() -> None:
    """Static: with the product down nothing but these rules writes the helper. For each status value at most one
    rule writes a light on a `ddx` expiry, and r0 (`dx`) only on the change INTO status 1: so a second light write
    inside a cycle would need a second helper change, which only the next stage's own action makes."""
    by_status: dict[str, list[int]] = {}
    for i, rule in enumerate(REP1):
        status = next(c["value"] for c in rule["conditions"] if c["address"].endswith("/status"))
        timed = next(c["operator"] for c in rule["conditions"] if c["address"].endswith("/lastupdated"))
        writes_light = any(a["address"].startswith("/groups/") for a in rule["actions"])
        if writes_light and timed == "ddx":
            by_status.setdefault(status, []).append(i)
    assert by_status == {"1": [1], "2": [2]}
    # every ddx rule moves the helper to a DIFFERENT status, so its own condition cannot re-match after it fires
    for rule in REP1[1:]:
        own = next(c["value"] for c in rule["conditions"] if c["address"].endswith("/status"))
        new = next(a["body"]["status"] for a in rule["actions"] if a["address"].startswith("/sensors/"))
        assert str(new) != own
