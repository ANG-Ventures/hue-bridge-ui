"""The capacity reserve on the live number ("compile a plan sized to available − reserve + 1 ->
refused by the bridge-reported number, not by our arithmetic"). Compile only: nothing is written.

Offline it runs against the RuleBridge's reported count; `--mode acceptance` reads Middle's.
"""

from __future__ import annotations

import pytest

from hue_bridge_ui.backend import CompileError, Reason
from hue_bridge_ui.capacity import RESERVE
from hue_bridge_ui.core.bundle import BUNDLE_LINK_CAP
from hue_bridge_ui.model.automation import Automation, Behavior, GroupPower, SetGroup
from tests.compiler.conftest import Rig


def _n_rules(n: int) -> Automation:
    # n independent single-rule programs (no memory sensors): delta = {"rules": n}
    return Automation("cap", "cap", tuple(Behavior(GroupPower("82", on=bool(i % 2)), (SetGroup("82", bri=1 + i),))
                                          for i in range(n)))


def test_plan_over_reserve_by_bridge_reported_free_count(crig: Rig) -> None:
    view = crig.backend.view(crig.stage.bridge_id)
    avail = view.capabilities["rules"]["available"]
    fits = avail - RESERVE["rules"]
    assert fits > 0, f"bridge reports {avail} free rules"
    if fits <= BUNDLE_LINK_CAP:  # one program per rule; past 64 creates the plan is LINK_CAP
        plan = crig.backend.compile(_n_rules(fits), view)
        assert plan.delta["rules"] == fits
    with pytest.raises(CompileError) as e:
        crig.backend.compile(_n_rules(fits + 1), view)
    assert e.value.reason is Reason.CAPACITY, e.value
    assert f"reports {avail} free" in e.value.detail, e.value.detail
    print(f"capacity: bridge reports rules available={avail}; {fits} compiles, {fits + 1} -> {e.value.reason.value}")
