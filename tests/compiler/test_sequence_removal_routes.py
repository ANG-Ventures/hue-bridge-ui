"""Generic receipt doors must not bypass sequence stop/restore ownership."""
from __future__ import annotations

import copy

import pytest

from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.model.effects import Sequence, Step
from hue_bridge_ui.writer.errors import WriteRefused
from tests.compiler.test_sequence_safety import sequence  # noqa: F401
from tests.compiler.test_install import r  # noqa: F401
from tests.web.test_programmer import _pc, _web


@pytest.mark.parametrize("loop", [False, True])
@pytest.mark.parametrize("active", [False, True])
@pytest.mark.parametrize("route", ["program", "direct", "http-program", "http-direct"])
def test_generic_sequence_removal_refuses_without_writes(sequence, active, route, loop, monkeypatch):
    r, eng, svc = sequence
    receipt = svc.install_sequence(r.w.bridge_id, "Sequence",
        Sequence((Step((0.3, 0.3), 60), Step((0.5, 0.4), 180)), 3, "82", loop=loop), "ace")
    op = svc.start_sequence(r.w.bridge_id, receipt.receipt_id, "ace") if active else None
    before = copy.deepcopy(r.rb.dump)
    count = len(r.rb.writes)
    journal = r.w.journal.path.read_bytes()
    calls = []
    original_uninstall, original_revert = r.be.uninstall, r.w.revert
    def uninstall(*args, **kwargs):
        calls.append("backend.uninstall")
        return original_uninstall(*args, **kwargs)
    def revert(*args, **kwargs):
        calls.append("writer.revert")
        return original_revert(*args, **kwargs)
    monkeypatch.setattr(r.be, "uninstall", uninstall)
    monkeypatch.setattr(r.w, "revert", revert)
    if route.startswith("http-"):
        c, headers = _web(r)
        url = f"/api/write/revert/{r.w.bridge_id}/{receipt.receipt_id}"
        if route == "http-program":
            url = f"/api/write/program/{r.w.bridge_id}/uninstall/{receipt.receipt_id}"
        response = c.post(url, headers=headers, json={"receipt_id": receipt.receipt_id})
        assert response.status_code == 403, response.text
        assert response.json()["reason"] == "sequence_requires_effects"
    else:
        with pytest.raises(WriteRefused, match="sequence_requires_effects"):
            if route == "program":
                _pc(r).uninstall(r.w.bridge_id, receipt.receipt_id, "ace")
            else:
                DirectControl({r.w.bridge_id: r.w}, principal="ace").revert(r.w.bridge_id, receipt.receipt_id)
    assert calls == []
    assert r.rb.dump == before and len(r.rb.writes) == count
    assert r.w.journal.path.read_bytes() == journal
    # Refusal preserves the dedicated cleanup path and its restoration receipt.
    if op:
        closed = svc.stop(op["op_id"], "ace")
        assert closed["restore"] and "failed" not in closed["restore"].values()
    svc.uninstall_sequence(r.w.bridge_id, receipt.receipt_id, "ace")
    assert svc.sequences(r.w.bridge_id) == []


def test_ordinary_direct_receipt_still_reverts(sequence):
    r, _, _ = sequence
    dc = DirectControl({r.w.bridge_id: r.w}, principal="ace")
    before = copy.deepcopy(r.rb.dump["lights"]["8"]["state"])
    receipt = dc.try_lights(r.w.bridge_id, {"8": {"on": True, "bri": 33}})
    reverted = dc.revert(r.w.bridge_id, receipt.receipt_id)
    assert reverted.source_snapshot["reverts"] == receipt.receipt_id
    assert r.rb.dump["lights"]["8"]["state"]["bri"] == before["bri"]
