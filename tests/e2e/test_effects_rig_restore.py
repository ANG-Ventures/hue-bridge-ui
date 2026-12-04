"""Coordinator effects adoption; the probe fixture replays its durable recovery obligation before yielding."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.e2e.probes_effects import Probe, RESULTS, probe, recover_probe  # noqa: F401  shared fixture


@pytest.mark.skipif(os.environ.get("HUE_BRIDGE_UI_RIG_RESTORE_ONLY") != "1", reason="coordinator adopt verb only")
def test_effects_restore(probe: Probe) -> None:
    recover_probe(probe)
    assert RESULTS.get("e9") is True
    record = Path(os.environ["HUE_BRIDGE_UI_RIG_RESTORE_RECORD"])
    record.write_text(json.dumps({"run": os.environ["HUE_BRIDGE_UI_COORDINATOR_RUN"], "e9": True}))
    record.chmod(0o600)
