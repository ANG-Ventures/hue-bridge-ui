"""Sequence uses the existing incomplete-install receipt inverse, never a tag sweep."""
from __future__ import annotations

import pytest

from hue_bridge_ui.backend.hue_v1_rules.sequence import compile_sequence
from hue_bridge_ui.core.address import Class
from hue_bridge_ui.core.receipts import RecordKind
from hue_bridge_ui.model.effects import Sequence, Step
from tests.compiler.test_install import R, r  # noqa: F401


class Killed(BaseException):
    pass


def test_sequence_kill_after_first_rule_reaps_rules_before_helper(r: R) -> None:
    before = {c: set(r.rb.dump.get(c) or {}) for c in ("rules", "sensors", "resourcelinks")}
    plan = compile_sequence("kill", "Kill", Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 3, "82"),
                            r.be.view(r.w.bridge_id))
    orig = r.w._log

    def kill(kind, payload):
        orig(kind, payload)
        if kind is RecordKind.outcome and payload.get("op") == 2:  # ops: stage helper, armed flag, r0, ...
            raise Killed()
    r.w._log = kill
    with pytest.raises(Killed):
        r.be.install(plan)
    assert len(set(r.rb.dump["rules"]) - before["rules"]) == 1
    assert len(set(r.rb.dump["sensors"]) - before["sensors"]) == 2
    r.reopen()
    at = len(r.rb.writes)
    assert len(r.be.reap_partial(r.w.bridge_id)) == 1
    deletes = [p.split("/")[1] for m, p, _, _ in r.rb.writes[at:] if m == "DELETE"]
    assert deletes == ["rules", "sensors", "sensors"]
    assert {c: set(r.rb.dump.get(c) or {}) for c in before} == before
    assert r.be.reap_partial(r.w.bridge_id) == []
