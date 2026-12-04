"""Writer fixtures: a WRITABLE fake bridge (the Middle baseline re-keyed raw) behind the real
TLS pin, and a `BridgeWriter` on it with a fresh journal + state.db per test.

The fake is seeded with three things the negatives need, all foreign (owner = the fixture's
iConnectHue key): the baseline's own iConnectHue scenes/rules, plus nothing Hue Bridge UI-owned.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.writer.allowlist import Allowlist
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.writer import BridgeWriter, light_signature
from tests.conftest import raw_dump
from tests.fakebridge import PKI, FakeBridge, serve, synthetic_key


@dataclass
class WRig:
    fb: FakeBridge
    w: BridgeWriter
    port: int
    pki: PKI
    keyfile: Path
    ours: str
    foreign: str
    tmp: Path

    def writer(self, allowlist: Allowlist | None = None, *, db: Path | None = None,
               store: str = "") -> BridgeWriter:
        """`store="x"` = a separate journal + db (a second, independent writer; the journal is single-writer)."""
        jdir = self.tmp / (f"journal-{store}" if store else "journal")
        return BridgeWriter.open("127.0.0.1", DEV_BRIDGE, self.keyfile, journal=jdir / "j.jsonl",
                                 db=db or self.tmp / (f"state-{store}.db" if store else "state.db"),
                                 allowlist=allowlist or Allowlist(frozenset({DEV_BRIDGE}), frozenset({DEV_BRIDGE})),
                                 ca_path=self.pki.ca, port=self.port)

    def structure(self) -> dict[str, Any]:
        """Every class, lights' state included, scenes with lightstates: the full-bridge diff surface."""
        d: dict[str, Any] = json.loads(json.dumps({k: self.fb.dump[k] for k in
                                   ("lights", "groups", "scenes", "rules", "schedules", "sensors", "resourcelinks")}))
        for sid in d["scenes"]:
            d["scenes"][sid]["lightstates"] = self.fb.lightstates.get(sid, {})
        for lid, light in d["lights"].items():
            light["state"] = light_signature(light["state"])
        return d


def foreign_owner_raw(fb: FakeBridge) -> str:
    owners = [str(r["owner"]) for r in fb.dump["rules"].values()]
    return max(set(owners), key=owners.count)


@pytest.fixture
def wrig(tmp_path: Path, pki_dir: PKI) -> Iterator[WRig]:
    ours, foreign = synthetic_key(), synthetic_key()
    dump, _ = raw_dump("192.0.2.201", ours, foreign)
    dump["_capabilities"] = {c: {"total": t, "available": 0} for c, t in FakeBridge._TOTALS.items()}
    fb = FakeBridge(dump, ours, writable=True)
    kf = tmp_path / "web.key"
    kf.write_text(ours + "\n")
    with serve(fb, pki_dir.leaf_cert, pki_dir.leaf_key) as port:
        rig = WRig(fb, None, port, pki_dir, kf, ours, foreign, tmp_path)  # type: ignore[arg-type]
        rig.w = rig.writer()
        try:
            yield rig
        finally:
            rig.w.close()
