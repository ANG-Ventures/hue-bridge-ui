"""Independent synthetic closed cluster on a TLS RuleBridge. Baseline resources supply device metadata only;
the real Mid Closet cluster remains unsupported. Import authorization exists in this test process only."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.writer.allowlist import Allowlist
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.writer import BridgeWriter
from tests.compiler.rulesim import RuleBridge
from tests.conftest import raw_dump
from tests.fakebridge import PKI, FakeBridge, serve, synthetic_key

MID_CLOSET = "51978"  # Middle's "Mid Closet Dimmer" iConnectHue bundle (17 rules; 24 links)
MID_SWITCH = "60"


@dataclass
class IRig:
    rb: RuleBridge
    w: BridgeWriter
    be: HueV1RulesBackend
    tmp: Path
    alerts: list[tuple[str, str, str]] = field(default_factory=list)

    def structure(self) -> dict[str, Any]:
        import json
        out: dict[str, Any] = json.loads(json.dumps({k: self.rb.dump[k] for k in ("rules", "sensors", "scenes", "resourcelinks")}))
        return out


def import_rig_bridge(ours: str, foreign: str, *, free_rules: int = 122) -> RuleBridge:
    dump, _ = raw_dump("192.0.2.201", ours, foreign)
    # Independent closed synthetic cluster; the real Mid Closet baseline is NOT importable (0/19).
    # Keep stable fixture ids for crash/id-reuse regressions, never weaken the preview's closure.
    dump["rules"] = {}
    for n in range(97, 114):
        button = {99: 1, 101: 2, 104: 3, 110: 4}.get(n, 1)
        dump["rules"][str(n)] = {
            "name": f"Synthetic {n}", "owner": foreign, "status": "enabled" if n in (99, 101, 104, 110) else "disabled",
            "recycle": False, "conditions": [
                {"address": f"/sensors/{MID_SWITCH}/state/buttonevent", "operator": "eq", "value": str(button * 1000)},
                {"address": f"/sensors/{MID_SWITCH}/state/lastupdated", "operator": "dx"},
                {"address": "/sensors/64/state/status", "operator": "eq", "value": "0"}],
            "actions": [{"address": "/groups/91/action", "method": "PUT", "body": {"on": True}}]}
    dump["rules"]["900"] = {**dump["rules"]["97"], "name": "Outside disabled sentinel", "conditions": []}
    dump["sensors"] = {sid: body for sid, body in dump["sensors"].items() if sid in (MID_SWITCH, "64", "65")}
    for sid in ("64", "65"):
        dump["sensors"][sid] = {"name": f"Synthetic memory {sid}", "type": "CLIPGenericStatus", "modelid": "memory",
                                "manufacturername": "test", "swversion": "1", "uniqueid": f"synthetic-{sid}",
                                "state": {"status": 0, "lastupdated": "2026-10-30T00:00:00"},
                                "config": {"on": True}, "recycle": False}
    dump["scenes"] = {str(n): {"name": f"Synthetic scene {n}", "owner": foreign, "recycle": False,
                               "lights": list(dump["groups"]["91"]["lights"]),
                               "lightstates": {lid: {"on": True} for lid in dump["groups"]["91"]["lights"]}}
                       for n in range(4)}
    dump["resourcelinks"] = {MID_CLOSET: {"name": "Synthetic closed cluster", "description": "Resources of Synthetic",
        "classid": 10011, "type": "Link", "owner": foreign, "recycle": False,
        "links": [f"/rules/{n}" for n in range(97, 114)] + ["/sensors/60", "/sensors/64", "/sensors/65"]
                 + [f"/scenes/{n}" for n in range(4)]}}
    caps: dict[str, dict[str, Any]] = {c: {"total": t} for c, t in FakeBridge._TOTALS.items()}
    # the fake reports available = total - used; `free_rules` sets the rule headroom
    caps["rules"] = {"total": len(dump["rules"]) + free_rules, "conditions": {"total": 1500, "available": 1076},
                     "actions": {"total": 1000, "available": 799}}
    dump["_capabilities"] = caps
    return RuleBridge(dump, ours, writable=True)


@pytest.fixture
def irig(tmp_path: Path, pki_dir: PKI, monkeypatch: pytest.MonkeyPatch) -> Iterator[IRig]:
    monkeypatch.setenv("HUE_BRIDGE_UI_IMPORT_BRIDGES", DEV_BRIDGE)
    monkeypatch.delenv("HUE_BRIDGE_UI_IMPORT_OWNER_LABELS", raising=False)
    ours, foreign = synthetic_key(), synthetic_key()
    rb = import_rig_bridge(ours, foreign)
    kf = tmp_path / "web.key"
    kf.write_text(ours + "\n")
    alerts: list[tuple[str, str, str]] = []
    with serve(rb, pki_dir.leaf_cert, pki_dir.leaf_key) as port:
        w = BridgeWriter.open("127.0.0.1", DEV_BRIDGE, kf, journal=tmp_path / "j" / "j.jsonl",
                              db=tmp_path / "state.db", allowlist=Allowlist(frozenset({DEV_BRIDGE}),
                                                                            frozenset({DEV_BRIDGE})),
                              ca_path=pki_dir.ca, port=port, alert=lambda k, b, d: alerts.append((k, b, d)))
        be = HueV1RulesBackend({DEV_BRIDGE: w}, alert=lambda k, b, d: alerts.append((k, b, d)))
        try:
            yield IRig(rb, w, be, tmp_path, alerts)
        finally:
            w.close()

