"""Coordinator-only P4C adoption; never creates decoys or selects foreign-delete rows."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.e2e.conftest import LiveRig
from tests.harness.canary import CanaryPlanter
from tests.harness.coordinator import require_owner
from tests.harness.p4c_recovery import restore_p4c


@pytest.mark.skipif(os.environ.get("HUE_BRIDGE_UI_RIG_RESTORE_ONLY") != "1", reason="coordinator adopt verb only")
def test_p4c_restore(p2: LiveRig) -> None:
    current = require_owner(p2.ip, p2.bridge_id)
    assert current is not None
    active = json.loads((current.parent / "active.json").read_text())
    old = current.parent / active["adopts"]
    # A failed session hook may have left a verified restore but retained ownership.
    # Follow that adoption's original obligation; never substitute a new baseline.
    seen: set[str] = set()
    while (old / "restored.json").is_file():
        if old.name in seen:
            raise RuntimeError("cyclic p4c adoption history")
        seen.add(old.name)
        import uuid
        original = json.loads((old / "restored.json").read_text())["adopts"]
        old = current.parent / str(uuid.UUID(original))
    while not (old / "e2e" / "p4c-canary.jsonl").is_file():
        if old.name in seen:
            raise RuntimeError("cyclic p4c adoption history")
        seen.add(old.name)
        parents = [p.parent for p in current.parent.glob("*/adopted")
                   if json.loads(p.read_text()).get("by") == old.name]
        if len(parents) != 1:
            raise RuntimeError("p4c adoption has no unique original obligation")
        old = parents[0]
    cp = CanaryPlanter(p2.ip, p2.bridge_id, p2.canary_key, ca=p2.ca, port=p2.port,
                       ledger=old / "e2e" / "p4c-canary.jsonl")
    try:
        restore_p4c(old, current, current.name, cp, p2.w.reader)
    finally:
        cp._http.close()


@pytest.mark.skipif(os.environ.get("HUE_BRIDGE_UI_RIG_RESTORE_ONLY") == "1", reason="never plant during adoption")
def test_recovery_roundtrip(p2: LiveRig) -> None:
    """One coordinator-owned canary, recovered against a v3 pre-write baseline; no door execution."""
    from tests.harness.coordinator import RESTORE_RECORD, save
    from tests.harness.p4c_recovery import NORMALISER_VERSION, normalise
    from tests.harness.snapshot import snapshot
    current = require_owner(p2.ip, p2.bridge_id)
    if current is None:
        pytest.skip("coordinator recovery drill only")
    save(current / "bridge-before.json", normalise(snapshot(p2.w.reader)))
    cp = CanaryPlanter(p2.ip, p2.bridge_id, p2.canary_key, ca=p2.ca, port=p2.port,
                       ledger=current / "e2e" / "p4c-canary.jsonl")
    try:
        cp.create("sensors", {"name": "recovery v3", "type": "CLIPGenericStatus", "modelid": "HueBridgeUIStandIn",
                              "manufacturername": "hue-bridge-ui-test", "swversion": "1.0", "uniqueid": "recovery-v3",
                              "recycle": False, "state": {"status": 0}, "config": {"on": True}})
        restore_p4c(current, current, current.name, cp, p2.w.reader)
        assert json.loads((current / RESTORE_RECORD).read_text())["canary_readback"] is True
        save(Path(os.environ["HUE_BRIDGE_UI_RIG_COMPLETION_RECORD"]),
             {"run": current.name, "tier": "live", "selection": "p4c_recovery", "restored": True,
              "normaliser_version": NORMALISER_VERSION, "pid": os.getpid()})
    finally:
        try:
            if errors := cp.cleanup():
                raise RuntimeError("recovery drill cleanup failed: " + "; ".join(errors))
        finally:
            cp._http.close()

