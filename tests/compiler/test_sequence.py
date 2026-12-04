"""Sequences: intentional timed loops, never an immediate feedback loop."""
from __future__ import annotations

from dataclasses import replace

import pytest

from hue_bridge_ui.backend import CompileError, Reason
from hue_bridge_ui.backend.hue_v1_rules.sequence import SEQUENCE_NAME_MAX, compile_sequence
from hue_bridge_ui.core.address import Class
from hue_bridge_ui.model.effects import Order, Sequence, Step
from tests.compiler.conftest import Rig
from tests.compiler.seqtools import switch


def spec(*, loop: bool = True) -> Sequence:
    return Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 3, "82", 1, loop=loop)


@pytest.mark.parametrize("loop", [True, False])
def test_sequence_visible_duration_and_uninstall(crig: Rig, loop: bool) -> None:
    s = spec(loop=loop)
    plan = compile_sequence("seq-test", "Sequence", s, crig.backend.view(crig.w.bridge_id), seed=17)
    assert len(plan.rules) == 3 and len(plan.sensors) == 2  # stage status + armed flag
    assert plan.rules[0].body["actions"][0]["body"]["transitiontime"] == 10
    before = set(crig.w.reader.full()["sensors"])
    receipt = crig.backend.install(plan)
    helper = next(o.addr.id for o in receipt.ops if o.addr.cls is Class.sensors)
    try:
        switch(crig.stage.fire, receipt, True)
        for i in range(12):
            state = crig.w.reader.full()
            assert state["lights"]["8"]["state"]["bri"] == (60 if i % 2 == 0 else 180) if loop or i < 2 else state["lights"]["8"]["state"]["bri"] == 180
            assert state["sensors"][helper]["state"]["status"] == (i % 2 + 1 if loop or i < 2 else 0)
            crig.stage.sleep(3)
    finally:
        switch(crig.stage.fire, receipt, False)
        crig.backend.uninstall(receipt)
    assert set(crig.w.reader.full()["sensors"]) == before


def test_sequence_capacity_and_foreign_scene(crig: Rig) -> None:
    view = crig.backend.view(crig.w.bridge_id)
    for available, passes in [(7, False), (8, True), (9, True)]:
        for cls, need in (("rules", 8), ("sensors", 7)):  # delta + reserve 5 (2 sensors)
            free = need + available - 8
            caps = {**view.capabilities, cls: {**view.capabilities[cls], "available": free}}
            if passes:
                compile_sequence("s", "S", spec(), replace(view, capabilities=caps))
            else:
                with pytest.raises(CompileError, match="reserve"):
                    compile_sequence("s", "S", spec(), replace(view, capabilities=caps))
    # Front/Back measured 13 free rules cannot hold a 16-step family plus reserve.
    caps = {**view.capabilities, "rules": {"total": 250, "available": 13}}
    with pytest.raises(CompileError, match="reserve"):
        compile_sequence("s", "S", replace(spec(), steps=spec().steps * 8), replace(view, capabilities=caps))
    with pytest.raises(CompileError) as e:
        compile_sequence("s", "S", replace(spec(), steps=(Step(scene="foreign"), Step((0.3, 0.3), 60))), view)
    assert e.value.reason in (Reason.MISSING, Reason.FOREIGN_SCENE)


def test_sequence_shuffle_deterministic(crig: Rig) -> None:
    view = crig.backend.view(crig.w.bridge_id)
    s = replace(spec(), order=Order.shuffled)
    assert compile_sequence("s", "S", s, view, seed=17) == compile_sequence("s", "S", s, view, seed=17)


def test_sequence_name_limit_is_the_compilers(crig: Rig) -> None:
    """SEQUENCE_NAME_MAX (the page's maxlength and the route's clamp) is exactly the longest name that compiles."""
    view = crig.backend.view(crig.w.bridge_id)
    compile_sequence("s", "x" * SEQUENCE_NAME_MAX, spec(), view)
    with pytest.raises(CompileError) as e:
        compile_sequence("s", "x" * (SEQUENCE_NAME_MAX + 1), spec(), view)
    assert e.value.reason is Reason.NAME_LENGTH
