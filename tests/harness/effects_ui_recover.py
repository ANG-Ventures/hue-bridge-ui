"""Coordinator effects-ui-recover selection: pay the durable UI debt, never run the UI gate."""
from __future__ import annotations

import json
import os
from pathlib import Path

from tests.e2e.probes_effects import RESULTS, Probe, probe, recover_probe  # noqa: F401
from tests.harness.effects_ui_recovery import recover_ui


def test_ui_recover(probe: Probe) -> None:
    # The shared probe fixture reopens rig-state/ui-product (a failed run's debt) through the
    # recording proxy before yielding. No scratch product, browser, stream or sequence is started.
    recover_ui(probe)
    recover_probe(probe)
    e9 = json.loads((probe.evidence / "leftovers.json").read_text())
    assert RESULTS.get("e9") is True and e9["e9"] is True and e9["ui_configs_left"] == []
    assert all(line.method == "DELETE" for line in probe.px.lines), "restore-only selection sent a PUT/POST"
    full = probe.reader.full()
    report = {"groups": len(full["groups"]), "configurations": probe.configs(), "light8": probe.light("8"),
              "e9": e9}
    probe.save("ui-recover", report)
    record = Path(os.environ["HUE_BRIDGE_UI_RIG_COMPLETION_RECORD"])
    record.write_text(json.dumps({"run": os.environ["HUE_BRIDGE_UI_COORDINATOR_RUN"], "selection": "effects-ui-recover",
                                  "ids": ["ui-recover"], "e9": True}))
    record.chmod(0o600)
    print("ui recovery PASS; restore-only")
