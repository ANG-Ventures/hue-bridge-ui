"""P4C adoption: replay only the old planter's canaries; certify fresh whole-bridge readback."""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path
from typing import Any

from hue_bridge_ui.core.receipts import verify_chain
from hue_bridge_ui.writer.journal import Journal
from tests.harness.canary import CanaryPlanter
from tests.harness.coordinator import RESTORE_RECORD, save
from tests.harness.snapshot import snapshot

CLASSES = ("lights", "groups", "scenes", "rules", "schedules", "sensors", "resourcelinks")
NORMALISER_VERSION = 3
LIVE_FIELDS = {
    "lights": {"state", "swupdate", "swupdate2"},
    "groups": {"state", "action"},
    "sensors": {"state", "swupdate", "swupdate2"},
    "rules": {"lasttriggered", "timestriggered"},
    "schedules": {"starttime"},
    "scenes": {"lastupdated", "lastupdate"},
}


_SCHEDULE_ADDRESS = re.compile(r"(?:^|/)schedules/(\d+)$")


def rule_driven_schedules(full: dict[str, Any]) -> list[str]:
    """Interval schedules (no `localtime`) whose `status` an enabled rule action writes: live automation state
    (iConnectHue's PT timers toggled by its own rules). Clock-form schedules are never in this set."""
    driven: set[str] = set()
    for rule in full["rules"].values():
        if not isinstance(rule, dict) or rule.get("status") != "enabled":
            continue
        for action in rule.get("actions") or []:
            m = _SCHEDULE_ADDRESS.search(str(action.get("address", ""))) if isinstance(action, dict) else None
            if m and isinstance(action.get("body"), dict) and "status" in action["body"]:
                driven.add(m.group(1))
    return sorted(sid for sid in driven
                  if isinstance(full["schedules"].get(sid), dict) and "localtime" not in full["schedules"][sid])


def normalise(full: dict[str, Any]) -> dict[str, Any]:
    """Versioned resource snapshot; never strip keys inside stored automation payloads."""
    volatile = rule_driven_schedules(full)

    def strip(cls: str, rid: str, body: dict[str, Any]) -> dict[str, Any]:
        out = {k: v for k, v in body.items() if k not in LIVE_FIELDS.get(cls, set())}
        if cls == "sensors" and isinstance(out.get("config"), dict):
            out["config"] = {k: v for k, v in out["config"].items()
                             if k not in {"reachable", "battery", "lastchange"}}
        if cls == "schedules" and rid in volatile:
            out.pop("status", None)
        return out
    return {"normaliser_version": NORMALISER_VERSION, "volatile_schedule_status": volatile,
            **{cls: {rid: strip(cls, rid, body) for rid, body in full[cls].items()} for cls in CLASSES}}


def restore_p4c(old: Path, current: Path, run: str, planter: CanaryPlanter, reader: Any) -> None:
    """No restore record until journal integrity, nonce-bound cleanup and fresh readbacks all pass."""
    # A retry must never inherit an earlier attempt's success certificate.
    (current / RESTORE_RECORD).unlink(missing_ok=True)
    prestate = json.loads((old / "bridge-before.json").read_text())
    if prestate.get("normaliser_version") != NORMALISER_VERSION:
        raise RuntimeError("unproven:legacy_prestate")
    reader.full()  # learn the whitelist before normalising the recorded pre-run snapshot
    baseline = normalise(reader.tokenise(reader.schedule_generations(prestate, "")))
    journal = old / "e2e" / "journal" / "j.jsonl"
    # The writer creates the file on its first append; a pre-write refusal leaves no journal.
    with_journal = Journal(journal)
    try:
        records = list(with_journal.records())
        verify_chain(records)
    finally:
        with_journal.close()
    ledger = old / "e2e" / "p4c-canary.jsonl"
    if planter._ledger != ledger or not ledger.is_file():
        raise RuntimeError("p4c recovery ledger missing or not bound to old run")
    intents = [json.loads(line) for line in ledger.read_text().splitlines() if line.strip()]
    intents = [row for row in intents if row.get("op") == "intent"]
    planter.adopt()
    if errors := planter.cleanup():
        raise RuntimeError("p4c canary cleanup incomplete: " + "; ".join(errors))
    # Check ALL recorded nonces, even those marked deleted: the ledger is not readback evidence.
    for cls in sorted({row["cls"] for row in intents}):
        live = planter._listing(cls)
        for row in (row for row in intents if row["cls"] == cls):
            if any(planter.is_ours(body, row, links=False) for body in live.values()):
                raise RuntimeError("p4c canary remains on readback")
    after = normalise(snapshot(reader))
    if after != baseline:
        raise RuntimeError("p4c normalized bridge snapshot differs from old pre-run snapshot")
    sha = hashlib.sha256(json.dumps(after, sort_keys=True).encode()).hexdigest()
    save(current / RESTORE_RECORD, {"run": run, "adopts": old.name, "snapshot_sha256": sha,
                                    "canary_readback": True, "journal_records": len(records)})
