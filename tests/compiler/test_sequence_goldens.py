"""Sequence goldens 32–36: compiled output and visible dwell, including entry and wrap."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from hue_bridge_ui.backend.hue_v1_rules.sequence import compile_sequence
from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.model.effects import Order, Sequence, Step
from hue_bridge_ui.writer.writer import Op, Plan
from tests.compiler.seqtools import switch
from tests.compiler.test_install import R, r  # noqa: F401


@pytest.mark.parametrize("golden", [32, 33, 34, 35, 36])
def test_sequence_golden(r: R, golden: int) -> None:
    colours = ((0.3, 0.3), (0.5, 0.4), (0.2, 0.5))
    levels = (60, 120, 180)
    scenes = []
    if golden == 33:
        for i in range(3):
            rec = r.w.execute(Plan(r.w.bridge_id, "golden:scene", (Op(OpKind.create,
                Address(Class.scenes, "$ref:scene"), {"name": f"Step {i}", "type": "LightScene",
                "lights": ["8"], "lightstates": {"8": {"on": True, "xy": list(colours[i]), "bri": levels[i]}}}),)),
                principal="ace")
            scenes.append(rec)
    count = 2 if golden in (32, 35, 36) else 3
    steps = tuple(Step(scene=rec.ops[0].addr.id) for rec in scenes) if scenes else tuple(
        Step(colours[i], levels[i]) for i in range(count))
    spec = Sequence(steps, 3, "82", 1.7 if golden == 36 else 1,
                    order=Order.shuffled if golden == 34 else Order.sequence, loop=golden != 35)
    before = r.structure()
    plan = compile_sequence(f"g{golden}", f"Golden {golden}", spec, r.be.view(r.w.bridge_id), seed=17)
    frozen = json.loads((Path(__file__).parent / "sequence_goldens" / f"{golden}.json").read_text())
    got = json.loads(json.dumps({"rules": [dict(o.body) for o in plan.rules],
                                 "permutation": plan.source_snapshot["permutation"]}))
    # Scene ids are allocated by the bridge, not part of the compiler contract.
    for rule in got["rules"]:
        for action in rule["actions"]:
            if "scene" in action["body"]:
                action["body"]["scene"] = f"scene{[x.ops[0].addr.id for x in scenes].index(action['body']['scene'])}"
    assert got == frozen
    receipt = r.be.install(plan)
    helper = next(o.addr.id for o in receipt.ops if o.addr.cls is Class.sensors)
    try:
        switch(r.rb.ext_set, receipt, True)
        # 0.1 s virtual ticks assert the whole visible dwell, not just boundaries.
        order = frozen["permutation"]
        for tick in range(count * 60 + 1):
            stage = tick // 30
            expected = order[min(stage, count - 1) if not spec.loop else stage % count]
            light = r.rb.dump["lights"]["8"]["state"]
            assert light["bri"] == levels[expected], (golden, tick, light)
            assert light["xy"] == list(colours[expected])
            status = r.rb.dump["sensors"][helper]["state"]["status"]
            assert status == (0 if not spec.loop and stage >= count else stage % count + 1)
            r.rb.advance(0.1)
    finally:
        switch(r.rb.ext_set, receipt, False)
        r.be.uninstall(receipt)
        assert r.structure() == before
        for rec in reversed(scenes):
            r.w.revert(rec.receipt_id, principal="ace")
