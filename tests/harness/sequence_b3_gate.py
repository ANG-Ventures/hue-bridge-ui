"""Coordinator-only seq-switch-stop measurement: stop-adjacent reads and exact restore predicate inputs.

Not a sequence gates acceptance replacement. Uses the same real product and durable recovery.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

from hue_bridge_ui.writer.writer import light_signature, signature_matches
from tests.e2e.probes_effects import RESULTS, Probe, probe, recover_probe  # noqa: F401
from tests.e2e.test_effects_bridge import ForeignRules, SPEC, SequenceProduct, canary_put, command, sequence_rules


def snapshot(p: Probe, helper: str) -> dict[str, Any]:
    rules = {}
    for rid in sequence_rules(p, helper):
        row = p.reader.get_class(f"rules/{rid}")
        rules[rid] = {k: row.get(k) for k in ("lasttriggered", "timestriggered", "actions", "conditions", "status")}
    return {"at": time.time(), "rules": rules, "helper": p.reader.get_class(f"sensors/{helper}"),
            "light": p.light("23")}


def test_b3_diagnostic(probe: Probe, monkeypatch: Any) -> None:
    p = probe
    monkeypatch.setenv("HUE_BRIDGE_UI_SEQUENCE_DIAGNOSTICS", "1")
    directory = p.evidence.parent / "sequence-b3-diagnostic"
    p.ledger.touch("23", p.light)
    oracle = light_signature(p.light("23"))
    prod = SequenceProduct(p, directory)
    watch = ForeignRules(p.reader)
    watch.start()
    record: dict[str, Any] = {"run": os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN"), "oracle": oracle, "reads": []}
    try:
        installed = command(prod, "install", spec=SPEC, name="switch-stop diagnostic")
        helper = installed["helper"]
        op = command(prod, "start", receipt=installed["receipt"])["op"]
        record["op"] = op
        time.sleep(9)  # actual rules advance through a whole cycle, without the seq-jitter calibration/window
        assert prod.sigterm()[1] == 0
        record["reads"].append({"phase": "before_stop", **snapshot(p, helper)})
        canary_put(p, "sensors", helper, "/state", {"flag": False})
        record["reads"].append({"phase": "after_stop", **snapshot(p, helper)})
        for _ in range(8):
            time.sleep(0.5)
            record["reads"].append({"phase": "settling", **snapshot(p, helper)})
        prod = SequenceProduct(p, directory)
        restored = command(prod, "op", op=op["op_id"])["op"]
        record["restored"] = restored
        record["reads"].append({"phase": "after_reconcile", **snapshot(p, helper)})
        assert restored["restore"]["23"] == "ok" and signature_matches(oracle, p.light("23")), restored
        # Negative control: a genuine later manual change must still refuse the deferred restore.
        stale_op = command(prod, "start", receipt=installed["receipt"])["op"]
        time.sleep(1.5)
        assert prod.sigterm()[1] == 0
        canary_put(p, "sensors", helper, "/state", {"flag": False})
        canary_put(p, "lights", "23", "/state", {"on": True, "bri": 77})
        record["reads"].append({"phase": "manual_change", **snapshot(p, helper)})
        prod = SequenceProduct(p, directory)
        stale = command(prod, "op", op=stale_op["op_id"])["op"]
        record["stale"] = stale
        assert stale["restore"]["23"] == "skipped_stale" and p.light("23")["bri"] == 77, stale
    except BaseException as exc:
        record["failure"] = str(exc)
        raise
    finally:
        prod.close()
        try:
            watch.stop()
            record["source_other"] = watch.foreign
            record["verdict"] = "discarded" if watch.foreign else "fail" if "failure" in record else "pass"
        finally:
            p.save("seq-switch-stop-diagnostic", record)
            recover_probe(p)
    assert not watch.foreign, watch.foreign
    assert RESULTS.get("e9") is True
    path = Path(os.environ["HUE_BRIDGE_UI_RIG_COMPLETION_RECORD"])
    path.write_text(json.dumps({"run": os.environ["HUE_BRIDGE_UI_COORDINATOR_RUN"],
                               "selection": "effects-bridge-b3", "ids": ["seq-switch-stop"], "e9": True}))
    os.chmod(path, 0o600)
