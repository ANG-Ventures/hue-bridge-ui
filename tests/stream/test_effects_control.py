"""Exercise the UI seam on the actual host engine, journal and loopback bridge."""
from pathlib import Path

import pytest

from hue_bridge_ui.control.effects import EffectsControl
from hue_bridge_ui.runtime import ServiceObligations
from hue_bridge_ui.writer.errors import WriteRefused
from tests.stream.test_engine import B, CANDLE, ERig, _light8_never_restores, _wait, erig  # noqa: F401
from tests.writer.conftest import wrig  # noqa: F401


def test_start_stop_dismiss_survives_adapter_restart(erig: ERig, tmp_path: Path) -> None:
    db = tmp_path / "ui.db"
    control = EffectsControl({B: erig.eng}, db, ServiceObligations({B: erig.eng}))
    try:
        assert control.bridges() == frozenset({B})
        row = control.start(B, ("8",), CANDLE, "ace")
        assert row["state"] == "running"
        assert control.ops()[0]["op_id"] == row["op_id"]
        with pytest.raises(WriteRefused, match="host_op_active"):
            control.dismiss(row["op_id"], "ace")
        stopped = control.stop(row["op_id"], "ace")
        assert stopped["state"] == "closed"
        assert stopped["restore"] == {"8": "ok"}
        assert control.ops()[0]["state"] == "closed"
        with pytest.raises(WriteRefused, match="not_restorable"):
            control.restore(row["op_id"], "ace")
        control.dismiss(row["op_id"], "ace")
        assert control.ops() == []
    finally:
        control.close()
    reopened = EffectsControl({B: erig.eng}, db, ServiceObligations({B: erig.eng}))
    try:
        assert reopened.ops() == []
    finally:
        reopened.close()


@pytest.mark.parametrize("action", ["restore", "dismiss"])
def test_closed_failure_uses_obligation_not_host_stop(erig: ERig, tmp_path: Path, action: str) -> None:
    from hue_bridge_ui.stream.service import restore_obligations
    from hue_bridge_ui.writer.writer import light_signature
    control = EffectsControl({B: erig.eng}, tmp_path / "ui.db", ServiceObligations({B: erig.eng}))
    try:
        pre = light_signature(erig.light("8"))
        row = control.start(B, ("8",), CANDLE, "ace")
        _wait(lambda: len(erig.hub.packets) > 3)
        with pytest.MonkeyPatch.context() as mp:
            _light8_never_restores(erig, mp)
            stopped = control.stop(row["op_id"], "ace")
        assert stopped["state"] == "closed" and stopped["restore"] == {"8": "failed"}
        assert len(restore_obligations(erig.eng)) == 1
        if action == "restore":
            restored = control.restore(row["op_id"], "ace")
            assert restored["restore"] == {"8": "ok"}
            assert light_signature(erig.light("8")) == pre
        else:
            keep = erig.light("8")
            control.dismiss(row["op_id"], "ace")
            assert control.ops() == [] and erig.light("8") == keep
        assert restore_obligations(erig.eng) == []
    finally:
        control.close()


def test_missing_sequence_service_refuses_instead_of_success(erig: ERig, tmp_path: Path) -> None:
    control = EffectsControl({B: erig.eng}, tmp_path / "ui.db", ServiceObligations({B: erig.eng}))
    try:
        assert control.sequences(B) == []
        with pytest.raises(WriteRefused, match="sequence_unavailable"):
            control.start_sequence(B, "not-a-receipt", "ace")
        with pytest.raises(WriteRefused, match="bridge_not_effects"):
            control.start("other", ("8",), CANDLE, "ace")
    finally:
        control.close()
