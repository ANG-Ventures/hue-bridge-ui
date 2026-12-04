"""Interrupted sequence installs recover using the compiler's existing partial receipt path."""
from typing import Any

import pytest

from hue_bridge_ui.backend.hue_v1_rules.sequence import compile_sequence
from hue_bridge_ui.core.receipts import Receipt, RecordKind, landed_create
from hue_bridge_ui.model.effects import Sequence, Step
from tests._fixtures import DEV_BRIDGE
from tests.compiler.test_install import R, r  # noqa: F401


class Killed(BaseException):
    pass


def test_sequence_killed_after_first_rule_reaps_rules_before_helper(r: R) -> None:
    before = r.structure()
    spec = Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 3, "82")
    plan = compile_sequence("interrupted", "Partial sequence", spec, r.be.view(DEV_BRIDGE), seed=1)
    original = r.w._log
    # the plan creates its helper sensors (incl. the armed flag) first; kill on the first RULE
    first_rule = next(i for i, o in enumerate(plan.ops) if o.addr.cls.value == "rules")

    def log(kind: RecordKind, payload: Any) -> None:
        original(kind, payload)
        if kind is RecordKind.outcome and payload.get("op") == first_rule:
            raise Killed()  # first rule landed and journaled; no completed receipt

    r.w._log = log
    with pytest.raises(Killed):
        r.be.install(plan)
    assert any(c == "rules" for c, _ in r.ours_on_bridge())
    assert any(c == "sensors" for c, _ in r.ours_on_bridge())
    r.reopen()
    for receipt in r.be.inspect(DEV_BRIDGE):
        if isinstance(receipt, Receipt):
            for op in receipt.ops:
                if landed_create(op):
                    r.px.index.by[(DEV_BRIDGE, op.addr.cls, op.addr.id)] = receipt
    r.be.reap_partial(DEV_BRIDGE)
    assert r.ours_on_bridge() == []
    assert r.structure() == before
    assert not r.px.unexplained()
