"""The 31 frozen goldens on the engine, through the real stack.

    BridgeWriter -> recording proxy -> engine HTTPS (test PKI, leaf CN = engine bridge id) -> engine
    -> fake Z2M (in-process broker)

Per golden: `expect` met, the frozen `compiled` block equal to `HueV1RulesBackend`'s output (here via
`OwnEngineBackend`, which adds only the profile check), uninstall leaves no residue, and FIRE ORDER (the
engine's `fires/` intent order) equal to `RuleBridge.fired` for the same golden, both mapped to the
plan's rule index. Stand-ins are CLIP sensors the canary key creates through `POST /sensors`.
"""

from __future__ import annotations

import json
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

import pytest

from hue_bridge_ui.backend import CompiledPlan
from hue_bridge_ui.backend.own_engine import OwnEngineBackend
from hue_bridge_ui.core.address import Class
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.engine import api
from hue_bridge_ui.writer.allowlist import Allowlist
from hue_bridge_ui.writer.writer import BridgeWriter
from tests.compiler.conftest import Rig as CRig
from tests.compiler.conftest import crig  # noqa: F401  (the RuleBridge oracle rig, for fire order)
from tests.compiler.harness import GOLDEN_COUNT, load_goldens, run_golden, unresolve_plan
from tests.compiler.rulesim import RuleBridge
from tests.engine.conftest import ENGINE_ID, Rig, make_rig
from tests.fakebridge import make_pki
from tests.harness.recording_proxy import RecordingProxy, make_reader, serve_proxy

GOLDENS = load_goldens()
_STANDIN_BASE = {"modelid": "HueBridgeUIStandIn", "swversion": "1.0", "manufacturername": "hue-bridge-ui-test"}


@dataclass
class EngineStage:
    """The third `Stage` (beside OfflineStage/LiveStage): the engine under a VirtualClock."""

    r: Rig
    w: BridgeWriter
    bridge_id: str = ENGINE_ID
    planted: list[str] = field(default_factory=list)

    def begin(self) -> None:
        """Every golden starts at the same clock (Sat 2026-10-31 12:00:00), as the offline tier does."""
        e = self.r.e
        with e.lock:
            e.pump()
            self.r.clock.now = 0.0
            e.changed_at.clear()
            e.ddx_done.clear()
            e.expect.clear()
            e._last_wall_mono = (e.clock.wall(), e.clock.monotonic())

    def plant(self, sym: str, stype: str, modelid: str | None = None) -> str:
        out = self._canary("POST", "/sensors", {"name": f"standin {sym}", "type": stype,
                                                "uniqueid": f"standin-{sym}-{len(self.planted)}",
                                                **_STANDIN_BASE, **({"modelid": modelid} if modelid else {})})
        sid = str(out[0]["success"]["id"])
        self.planted.append(sid)
        return sid

    def _canary(self, method: str, path: str, body: Any = None) -> Any:
        _, out, _ = api.handle(self.r.e, method, f"/api/{self.r.canary_user}{path}", body)
        return out

    def fire(self, sid: str, state: Mapping[str, Any]) -> None:
        self.r.e.pump()
        out = self._canary("PUT", f"/sensors/{sid}/state", dict(state))
        assert "error" not in json.dumps(out), out

    def sleep(self, s: float) -> None:
        self.r.settle(s)

    def now(self) -> datetime:
        return self.r.clock.t0 + timedelta(seconds=self.r.clock.now)

    def cleanup(self) -> list[str]:
        errs = []
        for sid in self.planted:
            out = self._canary("DELETE", f"/sensors/{sid}")
            if "error" in json.dumps(out):
                errs.append(f"{sid}: {out}")
        self.planted.clear()
        return errs


@dataclass
class EngineRig:
    stage: EngineStage
    backend: OwnEngineBackend
    proxy: RecordingProxy


@pytest.fixture(scope="module")
def erig(tmp_path_factory: pytest.TempPathFactory) -> Iterator[EngineRig]:
    tmp = tmp_path_factory.mktemp("t1")
    r = make_rig(tmp / "engine")
    pki = make_pki(tmp / "engine-pki", ENGINE_ID)
    ppki = make_pki(tmp / "proxy-pki", ENGINE_ID)
    (tmp / "web.key").write_text(r.web_user + "\n")
    (tmp / "canary.key").write_text(r.canary_user + "\n")
    with api.serve(r.e, pki.leaf_cert, pki.leaf_key) as port:
        keys = {r.web_user: "web", r.canary_user: "canary"}
        px = RecordingProxy(ENGINE_ID, "127.0.0.1", port, pki.ca,
                            make_reader("127.0.0.1", ENGINE_ID, tmp / "web.key", ca=pki.ca, port=port), keys,
                            tmp / "proxy.jsonl")
        with serve_proxy(px, ppki.leaf_cert, ppki.leaf_key) as pport:
            w = BridgeWriter.open("127.0.0.1", ENGINE_ID, tmp / "web.key", journal=tmp / "j" / "j.jsonl",
                                  db=tmp / "j" / "state.db",
                                  allowlist=Allowlist(frozenset({ENGINE_ID}), frozenset({ENGINE_ID})),
                                  ca_path=pki.ca, port=port, write_via=("127.0.0.1", pport, ppki.ca))
            try:
                yield EngineRig(EngineStage(r, w), OwnEngineBackend({ENGINE_ID: w}), px)
            finally:
                w.close()
                r.e.store.close()


def _rule_index(w: BridgeWriter, receipt_id: str) -> dict[str, int]:
    rc = w.store.get(receipt_id)
    assert rc is not None
    ids = [o.addr.id for o in rc.ops if o.kind is OpKind.create and o.addr.cls is Class.rules]
    return {rid: i for i, rid in enumerate(ids)}


def _structure(w: BridgeWriter) -> dict[str, Any]:
    full = w.reader.full()
    return {"rules": sorted(full["rules"]), "sensors": sorted(full["sensors"])}


def test_all_goldens_present() -> None:
    assert len(GOLDENS) == GOLDEN_COUNT


@pytest.mark.parametrize("g", GOLDENS, ids=[g["_file"].removesuffix(".json") for g in GOLDENS])
def test_golden_engine(erig: EngineRig, crig: CRig, g: dict[str, Any]) -> None:  # noqa: F811
    st = erig.stage
    seen: list[dict[str, Any]] = []

    def on_compiled(plan: CompiledPlan, ids: dict[str, str]) -> None:
        seen.append(unresolve_plan(plan, ids))

    before = _structure(st.w)
    n0 = len(st.r.e.fires.records)
    res = run_golden(st, erig.backend, g, live=False, on_compiled=on_compiled)
    assert not res.error, res.error
    assert seen and seen[0] == g["compiled"], f"compiled output drifted:\n{json.dumps(seen[0], indent=1)}"
    assert res.ok, res.mismatches
    assert _structure(st.w) == before, "uninstall left residue"
    assert not erig.proxy.unexplained(), [x.as_json() for x in erig.proxy.unexplained()]
    eidx = _rule_index(st.w, res.receipt)
    engine_order = [eidx[r["rule_id"]] for r in st.r.e.fires.records[n0:]
                    if r["kind"] == "intent" and r.get("rule_id") in eidx]

    # the oracle: the same golden on RuleBridge
    assert crig.fb is not None and isinstance(crig.fb, RuleBridge)
    rb: RuleBridge = crig.fb
    f0 = len(rb.fired)
    ores = run_golden(crig.stage, crig.backend, g, live=False)
    assert ores.ok, ores.mismatches
    oidx = _rule_index(crig.w, ores.receipt)
    oracle_order = [oidx[rid] for _, rid in rb.fired[f0:] if rid in oidx]
    assert engine_order == oracle_order, f"fire order: engine {engine_order} vs RuleBridge {oracle_order}"
    assert engine_order or g["expect"].get("unchanged") or not g.get("fire") or g["name"].endswith(
        ("outside", "excluded", "skip", "cancelled", "stopped")), "nothing fired"


def test_error_envelopes_settle_in_the_proxy(erig: EngineRig) -> None:
    """The spike's `address: "/"` defect: every error the engine answers names the real address, so a
    refused write leaves no pending intent in the recording proxy."""
    st = erig.stage
    out = st._canary("PUT", "/rules/9999", {"name": "x"})
    assert out[0]["error"]["address"] == "/rules/9999"
    out = st._canary("POST", "/sensors", {"name": "x", "type": "ZLLSwitch"})
    assert out[0]["error"]["address"] == "/sensors/type"
    assert not [x for x in erig.proxy.lines if x.outcome == "pending"]
