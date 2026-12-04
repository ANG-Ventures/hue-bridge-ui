"""Product service on the same rule-executing fake used by compiler goldens."""
from __future__ import annotations

import pytest

from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.control.sequence import SequenceService
from hue_bridge_ui.core.address import Class
from hue_bridge_ui.model.effects import Sequence, Step
from hue_bridge_ui.stream.engine import StreamEngine
from hue_bridge_ui.writer.allowlist import Allowlist
from hue_bridge_ui.writer.errors import WriteRefused
from hue_bridge_ui.writer.v2 import V2Writer
from hue_bridge_ui.writer.writer import light_signature
from tests.compiler.conftest import Rig
from tests.compiler.seqtools import armed, switch


@pytest.mark.parametrize("ending", ["stop", "uninstall", "switch", "stale"])
def test_sequence_service_start_stop_uninstall(crig: Rig, ending: str) -> None:
    w = crig.w
    w.allowlist = Allowlist(w.allowlist.writable, w.allowlist.test_destructive, frozenset({w.bridge_id}))
    v2 = V2Writer.open(w, crig.tmp / "sequence-journal", crig.tmp / "sequence-state.db")
    eng = StreamEngine(v2, app_id="test", transport_factory=None, restore_settle_s=0, restore_retry_s=0)
    svc = SequenceService(HueV1RulesBackend({w.bridge_id: w}), {w.bridge_id: eng})
    pre = light_signature(eng._light("8")["state"])
    r = svc.install_sequence(w.bridge_id, "Sequence", Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 3, "82"), "ace")
    try:
        assert len(svc.sequences(w.bridge_id)) == 1
        op = svc.start_sequence(w.bridge_id, r.receipt_id, "ace")
        assert op["residency"] == "bridge" and op["state"] == "running"
        assert eng._light("8")["state"]["bri"] == 60
        with pytest.raises(WriteRefused):
            svc.start_sequence(w.bridge_id, r.receipt_id, "ace")
        assert svc.reconcile() == []
        # Budget is bridge-wide and includes helpers started by switches (not just journal ops).
        from hue_bridge_ui.model.effects import EffectError
        from dataclasses import replace
        fast = replace(Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 3, "82"), dwell_s=2)
        with pytest.raises(WriteRefused, match="sequence_budget"):
            svc.install_sequence(w.bridge_id, "Over budget", fast, "ace")
        with pytest.raises(EffectError):
            replace(fast, dwell_s=1)
        with pytest.raises(EffectError):
            replace(fast, steps=fast.steps * 9)
        crig.stage.sleep(3)
        assert eng._light("8")["state"]["bri"] == 180
        if ending in ("switch", "stale"):
            helper = armed(r)
            switch(crig.stage.fire, r, False)
            if ending == "stale":
                assert crig.fb is not None
                crig.fb.dump["lights"]["8"]["state"]["bri"] = 77
            # Inject wall time matching the simulator's UTC, rather than making old fixtures fresh.
            from datetime import UTC, datetime
            stamp = w.reader.full()["sensors"][helper]["state"]["lastupdated"]
            eng._now = lambda: datetime.fromisoformat(stamp).replace(tzinfo=UTC).timestamp() + 1
            assert svc.reconcile() == [op["op_id"]]
            closed = v2.store.op(op["op_id"])
            assert closed is not None
            assert closed["restore"]["8"] == ("skipped_stale" if ending == "stale" else "ok")
            if ending == "stale":
                assert eng._light("8")["state"]["bri"] == 77
        elif ending == "uninstall":
            svc.uninstall_sequence(w.bridge_id, r.receipt_id, "ace")
            closed = v2.store.op(op["op_id"])
            assert closed is not None and closed["restore"]["8"] == "ok"
        else:
            closed = svc.stop(op["op_id"], "ace")
            assert closed["restore"]["8"] == "ok"
        if ending != "stale":
            assert light_signature(eng._light("8")["state"]) == pre
        if ending != "uninstall":
            svc.uninstall_sequence(w.bridge_id, r.receipt_id, "ace")
        assert svc.sequences(w.bridge_id) == []
    finally:
        for op in v2.store.open_ops(w.bridge_id):
            svc.stop(op["op_id"], "ace")
        # A failed assertion still removes every receipted helper/rule.
        if w.store.lookup(w.bridge_id, Class.sensors, r.ops[0].addr.id):
            svc.uninstall_sequence(w.bridge_id, r.receipt_id, "ace")
        # crig is session-scoped; do not leave its interlock bound to this closed op store.
        w.driven_lights = lambda: frozenset()
        v2.close()
