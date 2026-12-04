"""Preflight failure cleanup cannot overwrite an unrelated light change."""
from __future__ import annotations

from types import SimpleNamespace

import pytest

from tests.harness import effects_ui_gate as gate
from tests.harness.ledger import Ledger
from tests.e2e.probes_effects import _e9


@pytest.mark.parametrize("preflight", [True, False])
def test_ui_light_debt_only_for_mutating_runs(tmp_path, monkeypatch, preflight):
    evidence = tmp_path / "probe"
    evidence.mkdir()
    key = tmp_path / "fixture-key"
    key.write_text("fixture-only")
    monkeypatch.setenv("HUE_BRIDGE_UI_UI_IMAGE", "fixture")
    monkeypatch.setenv("HUE_BRIDGE_UI_COORDINATOR_RUN", "fixture")
    monkeypatch.setenv(f"HUE_BRIDGE_UI_KEYFILE_{gate.B}", str(key))
    monkeypatch.setenv(f"HUE_BRIDGE_UI_CLIENTKEYFILE_{gate.B}", str(key))
    state = {"on": True, "bri": 100}
    writes = []
    debts = []
    ledger = Ledger(tmp_path / "recovery.json", "fixture")
    def restore(lid):
        writes.append(lid)
        state.update(ledger.lights[lid])
    p = SimpleNamespace(evidence=evidence, configs=lambda: [], reader=SimpleNamespace(full=lambda: {cls: {} for cls in
        ("lights", "groups", "scenes", "rules", "sensors", "schedules", "resourcelinks")}),
        light=lambda lid: dict(state), ledger=ledger, restore=restore, web_id="fixture", canary_id="other",
        ip="127.0.0.1", w=SimpleNamespace(_session=SimpleNamespace(_base="https://127.0.0.1:1234")),
        px=SimpleNamespace(log_path=tmp_path / "proxy.jsonl", lines=[], unexplained=lambda: []),
        save=lambda *args: None)
    def docker(command, **kwargs):
        if command[:2] == ["docker", "run"]:
            debts.append(dict(ledger.lights))
            state["bri"] = 200  # external change while preflight is starting
            raise RuntimeError("scratch startup failed")
        return SimpleNamespace(returncode=0)
    monkeypatch.setattr(gate.subprocess, "run", docker)
    monkeypatch.setattr(gate, "recover_ui", lambda p: None)
    monkeypatch.setattr(gate, "recover_probe", _e9)
    with pytest.raises(RuntimeError, match="scratch startup failed"):
        gate.run_ui(p, preflight=preflight)
    assert debts == ([{}] if preflight else [{"8": {"on": True, "bri": 100}}])
    assert writes == ([] if preflight else ["8"])
    assert state["bri"] == (200 if preflight else 100)
    assert not ledger.lights
