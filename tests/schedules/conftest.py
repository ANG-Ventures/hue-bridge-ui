"""Offline schedule rig: the Middle `RuleBridge` (writable fake + v1 rule engine +
virtual clock, with the measured schedule semantics) behind the real TLS pin; `BridgeWriter` writes
through the recording proxy and holds `hue_bridge_ui#sched` generations (`g1` current, `g2` the rekey target),
both whitelisted as `hue_bridge_ui#sched` on the fake.

Built here, not in `tests/compiler/conftest.py` (owned by the compiler harness): the same parts
(`offline_rule_bridge`, `OfflineStage`, `RecordingProxy`), plus the sched keys.
"""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path

import pytest

from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.bridge.client import hmac8
from hue_bridge_ui.writer.allowlist import Allowlist
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.writer import BridgeWriter
from tests.compiler.conftest import OfflineStage, offline_rule_bridge
from tests.compiler.rulesim import RuleBridge
from tests.fakebridge import PKI, make_pki, serve, synthetic_key
from tests.harness.recording_proxy import RecordingProxy, make_reader, serve_proxy


@dataclass
class SRig:
    rb: RuleBridge
    proxy: RecordingProxy
    tmp: Path
    ca: Path
    port: int
    via: tuple[str, int, Path]
    keys: dict[str, str]  # name -> raw (web, g1, g2, canary); test-synthetic
    alerts: list[tuple[str, str, str]] = field(default_factory=list)
    w: BridgeWriter = field(init=False)
    backend: HueV1RulesBackend = field(init=False)
    stage: OfflineStage = field(init=False)

    def token(self, gen: str) -> str:
        return f"key:sched@{hmac8(self.keys[gen], b'')}"

    def alert(self, kind: str, bridge: str, detail: str) -> None:
        self.alerts.append((kind, bridge, detail))

    def open(self, *gens: str) -> BridgeWriter:
        """(Re)open the writer on the same journal + store with sched generations `gens` (current first)."""
        if hasattr(self, "w"):
            self.w.close()
        self.w = BridgeWriter.open("127.0.0.1", DEV_BRIDGE, self.tmp / "web.key",
                                   journal=self.tmp / "journal" / "j.jsonl", db=self.tmp / "state.db",
                                   allowlist=Allowlist(frozenset({DEV_BRIDGE}), frozenset({DEV_BRIDGE})),
                                   ca_path=self.ca, port=self.port, write_via=self.via, alert=self.alert,
                                   sched_keys=tuple(self.tmp / f"{g}.key" for g in gens))
        self.backend = HueV1RulesBackend({DEV_BRIDGE: self.w}, alert=self.alert)
        self.stage = OfflineStage(self.rb, self.w, DEV_BRIDGE)
        return self.w


@pytest.fixture(scope="session")
def proxy_pki(tmp_path_factory: pytest.TempPathFactory) -> PKI:
    return make_pki(tmp_path_factory.mktemp("p4a-proxy-pki"), DEV_BRIDGE)


@pytest.fixture
def srig(tmp_path: Path, pki_dir: PKI, proxy_pki: PKI) -> Iterator[SRig]:
    keys = {n: synthetic_key() for n in ("web", "foreign", "g1", "g2", "canary")}
    rb = offline_rule_bridge(keys["web"], keys["foreign"])
    # the sched + canary keys are minted through the cloud link path: the bridge lists them (and stores them in a
    # schedule command) by their `hue-application-id` (measured on a bridge)
    rb.cloud_keys.update(keys[n] for n in ("g1", "g2", "canary"))
    for n, name in (("g1", "hue_bridge_ui#sched"), ("g2", "hue_bridge_ui#sched"), ("canary", "hue_bridge_ui#canary")):
        rb.dump["config"]["whitelist"][rb.stored_username(keys[n])] = {"name": name}
    rb.extra_keys[keys["canary"]] = "canary"
    for n in ("web", "g1", "g2"):
        (tmp_path / f"{n}.key").write_text(keys[n] + "\n")
    labels = {hmac8(keys[g], b""): "sched" for g in ("g1", "g2")}
    with serve(rb, pki_dir.leaf_cert, pki_dir.leaf_key) as port:
        preader = make_reader("127.0.0.1", DEV_BRIDGE, tmp_path / "web.key", ca=pki_dir.ca, port=port, labels=labels)
        preader.learn_aliases([keys["g1"], keys["g2"]])
        px = RecordingProxy(DEV_BRIDGE, "127.0.0.1", port, pki_dir.ca, preader,
                            {keys["web"]: "web", keys["canary"]: "canary", keys["g1"]: "sched", keys["g2"]: "sched"},
                            tmp_path / "proxy.jsonl")
        with serve_proxy(px, proxy_pki.leaf_cert, proxy_pki.leaf_key) as pport:
            r = SRig(rb, px, tmp_path, pki_dir.ca, port, ("127.0.0.1", pport, proxy_pki.ca), keys)
            r.open("g1", "g2")
            r.stage.begin()
            try:
                yield r
            finally:
                r.w.close()
                px.close()  # its own read-only client + upstream transport (tests/conftest.py fd guard)
                px.reader.close()
