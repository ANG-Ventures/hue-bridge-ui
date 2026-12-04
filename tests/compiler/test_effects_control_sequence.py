"""The concrete adapter delegates bridge ops to the installed sequence service."""
from pathlib import Path

from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.control.effects import EffectsControl
from hue_bridge_ui.runtime import ServiceObligations
from hue_bridge_ui.control.sequence import SequenceService
from hue_bridge_ui.model.effects import Sequence, Step
from hue_bridge_ui.stream.engine import StreamEngine
from hue_bridge_ui.writer.allowlist import Allowlist
from hue_bridge_ui.writer.v2 import V2Writer
from hue_bridge_ui.writer.writer import light_signature
from tests.compiler.conftest import Rig


def test_effects_control_bridge_lifecycle(crig: Rig, tmp_path: Path) -> None:
    w = crig.w
    w.allowlist = Allowlist(w.allowlist.writable, w.allowlist.test_destructive, frozenset({w.bridge_id}))
    v2 = V2Writer.open(w, tmp_path / "journal", tmp_path / "state.db")
    eng = StreamEngine(v2, app_id="test", transport_factory=None, restore_settle_s=0, restore_retry_s=0)
    svc = SequenceService(HueV1RulesBackend({w.bridge_id: w}), {w.bridge_id: eng})
    control = EffectsControl({w.bridge_id: eng}, tmp_path / "ui.db", ServiceObligations({w.bridge_id: eng}),
                             sequences=svc)
    pre = light_signature(eng._light("8")["state"])
    try:
        receipt = control.install_sequence(w.bridge_id, "UI sequence",
            Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 3, "82"), "ace")
        assert control.sequences(w.bridge_id)[0]["receipt_id"] == receipt.receipt_id
        op = control.start_sequence(w.bridge_id, receipt.receipt_id, "ace")
        assert control.ops()[0]["op_id"] == op["op_id"]
        stopped = control.stop(op["op_id"], "ace")
        assert stopped["residency"] == "bridge" and stopped["restore"] == {"8": "ok"}
        assert light_signature(eng._light("8")["state"]) == pre
        control.dismiss(op["op_id"], "ace")
        assert control.ops() == []
        control.uninstall_sequence(w.bridge_id, receipt.receipt_id, "ace")
        assert control.sequences(w.bridge_id) == []
    finally:
        for op in v2.store.open_ops(w.bridge_id):
            svc.stop(op["op_id"], "ace")
        for row in svc.sequences(w.bridge_id):
            svc.uninstall_sequence(w.bridge_id, row["receipt_id"], "ace")
        control.close()
        v2.close()
        # the engine hooked its interlock onto the SESSION writer; a closed store must not outlive this test
        w.driven_lights = frozenset
