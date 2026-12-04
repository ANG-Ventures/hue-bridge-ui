"""The coordinator's adoption restore. Runs ONLY when the coordinator's
`adopt` verb sets HUE_BRIDGE_UI_RIG_RESTORE_ONLY=1; skipped (fixture never built) everywhere else.

Building `crig` runs the rig's preflight: `recover()` over the persistent rig-state dir the adopted
run left (light 8 from its recorded pre-state, installs reaped, stand-ins deleted rules-first by
ledger nonce, light read back). A preflight that cannot finish fails here and the adoption stays
unresolved. This test then reads the bridge back and writes nothing.
"""

from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from tests.compiler.conftest import Rig
from tests.compiler.harness import LIGHT, RESULTS


@pytest.mark.skipif(os.environ.get("HUE_BRIDGE_UI_RIG_RESTORE_ONLY") != "1", reason="coordinator adopt verb only")
def test_restore_from_adopted_journal(crig: Rig) -> None:
    full = crig.w.reader.full()
    light = full["lights"][LIGHT]["state"]
    standins = sorted(i for i, b in full["sensors"].items() if b.get("modelid") == "HueBridgeUIStandIn")
    print(f"\nrestore preflight: {RESULTS.get('preflight')}")
    print(f"restore readback: rules={len(full['rules'])} sensors={len(full['sensors'])} "
          f"light{LIGHT}=on:{light.get('on')} bri:{light.get('bri')} ct:{light.get('ct')} standins={standins}")
    assert standins == [], standins
    # the coordinator's proof that recovery ran to completion: a zero pytest exit
    # alone is not, since collect-only or a deselection exits 0 without building `crig`
    record = Path(os.environ["HUE_BRIDGE_UI_RIG_RESTORE_RECORD"])
    record.write_text(json.dumps({"run": os.environ["HUE_BRIDGE_UI_COORDINATOR_RUN"], "preflight": str(RESULTS.get("preflight"))}))
    os.chmod(record, 0o600)
