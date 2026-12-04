"""Foreign feedback through a delayed sequence helper must remain in cycle analysis."""
from dataclasses import replace

from hue_bridge_ui.backend.hue_v1_rules.compiler import find_cycle
from hue_bridge_ui.backend.hue_v1_rules.sequence import compile_sequence
from hue_bridge_ui.core.address import Class, Resource
from tests.compiler.test_sequence import spec


def test_sequence_timer_foreign_feedback_not_erased(crig):
    view = crig.backend.view(crig.w.bridge_id)
    plan = compile_sequence("cycle", "Cycle", spec(loop=False), view)
    ours = {f"r{i}": dict(op.body) for i, op in enumerate(plan.rules)}
    path = ours["r1"]["actions"][-1]["address"]
    foreign = {"status": "enabled", "conditions": [
        {"address": path + "/status", "operator": "eq", "value": "2"},
        {"address": path + "/lastupdated", "operator": "dx"}],
        "actions": [{"address": path, "method": "PUT", "body": {"status": 1}}]}
    resources = {**view.resources, (Class.rules, "999"): Resource(Class.rules, "999", foreign)}
    assert find_cycle(ours, replace(view, resources=resources)) is not None
    assert find_cycle({**ours, "foreign": foreign}, view) is not None
    assert find_cycle(ours, view) is None


def test_non_family_rule_of_ours_reading_the_helper_keeps_its_timer_edges(crig):
    """A rule of OURS that reads the helper but is not in the family must not have the family's
    timer edges into it stripped; the same rule as a foreign rule is already a cycle."""
    view = crig.backend.view(crig.w.bridge_id)
    plan = compile_sequence("cycle", "Cycle", spec(loop=False), view)
    ours = {f"r{i}": dict(op.body) for i, op in enumerate(plan.rules)}
    path = ours["r1"]["actions"][-1]["address"]
    other = {"status": "enabled", "conditions": [{"address": path + "/status", "operator": "eq", "value": "2"}],
             "actions": [{"address": path, "method": "PUT", "body": {"status": 1}}]}
    resources = {**view.resources, (Class.rules, "998"): Resource(Class.rules, "998", other)}
    assert find_cycle(ours, replace(view, resources=resources)) is not None
    assert find_cycle({**ours, "other": other}, view) is not None
