"""Probes on Middle (`selection probes`; rig coordinator only).

    scripts/rig_coordinator.py start <uuid> --web-key K --canary-key C --web-clientkey WC -- \\
        tests/e2e/probes_effects.py --bridge=<middle-id>

One session, tests in file order. Every Hue Bridge UI write goes through `BridgeWriter` / `V2Writer` (web key, behind the
recording proxy); the canary's v2 writes go through `tests.harness.canary.CanaryV2` (its own configurations only).
Light writes restore from the harness's OWN pre-read and read back with `signature_matches`.

  ids   `hue-application-id` of hue_bridge_ui#web and hue_bridge_ui#canary (GET /auth/v1); whether #canary has a clientkey
  exclusivity  lights 23/24: every group holding them; expect rooms 90/91 only, no entertainment configuration
  slot  every entertainment configuration on the bridge inactive, else record the holder and STOP (no writes)
  dtls  python-mbedtls; a throwaway `ours` configuration of light 8; start; DTLS PSK handshake; 10 s of frames;
        stop; `active_streamer` == hue_bridge_ui#web's application id
  rest-follows-frames  palette cycle on light 8 (period 4 s) for 60 s; v1 /lights/8 and v2 light sampled at 5 Hz; % of consecutive
        pairs differing on xy or bri -> A (>= 90 %) / B (<= 10 %) / partial
  sensor-edges sensor 31 (Mid Closet light level) vs light 24 full on/off: latency + delta per edge, 6 edges
  bridge-latency  stop packets, keep the socket: time to `inactive`, N = 5
  second-streamer  ours active on light 8; hue_bridge_ui#canary creates + starts its own configuration on light 23 (REST start only;
        no canary clientkey): refused vs takeover
  leftovers    every ours/canary configuration stopped + deleted, nothing active, every touched light == the pre-read

ONE obligation ledger (`tests.harness.ledger.Ledger`, `recovery.json`): every debt durable BEFORE the write that creates
it, retired only on a verified readback. Restore, recovery and adoption iterate it and nothing else.

Evidence JSON per probe in `$HUE_BRIDGE_UI_PROBE_EVIDENCE_DIR` (default `<rig state dir>/v02a-p0`); the session-finish
hook writes the coordinator's completion record only when every probe ran and the leftovers check holds. No key, clientkey or
`/api/<key>` ever enters a file (asserted on every save).
"""

from __future__ import annotations

import json
import math
import os
import socket
import struct
import threading
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import httpx
import pytest

from hue_bridge_ui.bridge.client import DEFAULT_CA, BridgeError, ReadOnlyBridgeClient, bridge_ssl_context
from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpKind, OpOutcome
from hue_bridge_ui.writer.allowlist import Allowlist
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.v2 import CFG, V2Writer
from hue_bridge_ui.writer.writer import BridgeWriter, Op, Plan, light_signature, restore_state, signature_matches
from tests.fakebridge import make_pki
from tests.harness.canary import CanaryV2
from tests.harness.coordinator import require_owner
from tests.harness.ledger import Ledger
from tests.harness.recording_proxy import RecordingProxy, make_reader, serve_proxy

B = DEV_BRIDGE
LIGHT, CLOSET_A, CLOSET_B, SENSOR = "8", "23", "24", "31"
PROBE_IDS = ("dtls", "ids", "rest-follows-frames", "sensor-edges", "bridge-latency", "second-streamer", "exclusivity")
RESULTS: dict[str, Any] = {"done": []}


# ---------------------------------------------------------------------------------- HueStream v2 framing
def huestream_frame(config_id: str, seq: int, channels: Mapping[int, tuple[float, float, float]]) -> bytes:
    """HueStream v2 (vendor-published Entertainment API protocol): `HueStream`, version 2.0, sequence id, 2 reserved,
    colour space 0x01 (xy + brightness), 1 reserved, the configuration id (36 ASCII), then per channel 7 bytes:
    channel id, x, y, brightness as big-endian uint16 over 0..0xffff."""
    head = b"HueStream" + bytes([0x02, 0x00, seq & 0xFF, 0x00, 0x00, 0x01, 0x00]) + config_id.encode("ascii")
    return head + b"".join(struct.pack(">BHHH", ch, round(x * 0xFFFF), round(y * 0xFFFF), round(b * 0xFFFF))
                           for ch, (x, y, b) in sorted(channels.items()))


HS_RETRANSMIT_S, HS_BUDGET_S = 1.0, 10.0  # DTLS flight retransmit interval (mbedtls doubles it) / overall budget


class Dtls:
    """DTLS 1.2 PSK client to UDP 2100 (python-mbedtls, TLS_PSK_WITH_AES_128_GCM_SHA256). The PSK lives only here."""

    def __init__(self, ip: str, identity: str, psk_hex: str, port: int = 2100) -> None:
        from mbedtls import tls
        self._tls = tls
        conf = tls.DTLSConfiguration(validate_certificates=False, ciphers=("TLS-PSK-WITH-AES-128-GCM-SHA256",),
                                     lowest_supported_version=tls.DTLSVersion.DTLSv1_2,
                                     highest_supported_version=tls.DTLSVersion.DTLSv1_2,
                                     pre_shared_key=(identity, bytes.fromhex(psk_hex)),
                                     handshake_timeout_min=HS_RETRANSMIT_S, handshake_timeout_max=HS_BUDGET_S)
        self.sock = tls.ClientContext(conf).wrap_socket(socket.socket(socket.AF_INET, socket.SOCK_DGRAM),
                                                        server_hostname=None)
        self.sock.settimeout(3.0)
        self.sock.connect((ip, port))

    def handshake(self, timeout: float = HS_BUDGET_S) -> float:
        """python-mbedtls' blocking `do_handshake` sits in `socket.recv` and never re-enters mbedtls, so a lost or
        ignored flight is never retransmitted (measured on the dtls probe). During the handshake the recv bound is the
        retransmit interval; a recv timeout is non-fatal: re-entering lets mbedtls' timer resend the flight. One
        overall budget; mbedtls' own SSL timeout (0x6800) at handshake_timeout_max is final."""
        t0 = time.monotonic()
        self.sock.settimeout(HS_RETRANSMIT_S)
        try:
            while True:
                try:
                    self.sock.do_handshake()
                    return time.monotonic() - t0
                except (self._tls.WantReadError, self._tls.WantWriteError, self._tls.HelloVerifyRequest,
                        TimeoutError):
                    if time.monotonic() - t0 > timeout:
                        raise TimeoutError("DTLS handshake") from None
                    self._flush()
                    time.sleep(0.01)
        finally:
            self.sock.settimeout(3.0)

    def _flush(self) -> None:
        """A retransmitted flight lands in python-mbedtls' outgoing memory buffer with WANT_READ, not WANT_WRITE,
        so `do_handshake` never sends it: push whatever is pending onto the socket."""
        buf = self.sock._buffer  # noqa: SLF001  python-mbedtls exposes no public flush
        pending = buf.peek_outgoing(4096)
        if pending:
            buf.consume_outgoing(self.sock._socket.send(pending))  # noqa: SLF001

    def send(self, data: bytes) -> None:
        self.sock.send(data)

    def close(self) -> None:
        try:
            self.sock.close()
        except Exception:  # noqa: BLE001  closing a dead stream is not a finding
            pass

    def __repr__(self) -> str:
        return "Dtls(<psk>)"


# ---------------------------------------------------------------------------------- the rig
@dataclass
class Probe:
    w: BridgeWriter
    v2: V2Writer
    px: RecordingProxy
    reader: ReadOnlyBridgeClient
    canary: CanaryV2
    ip: str
    web_id: str
    canary_id: str
    secrets: tuple[str, ...]
    web_psk: str | None
    evidence: Path
    ledger: Ledger
    _rids: dict[str, str] = field(default_factory=dict)  # v1 light id -> v2 rid

    def light(self, lid: str) -> dict[str, Any]:
        return dict(self.reader.get_class(f"lights/{lid}")["state"])

    def configs(self) -> list[dict[str, Any]]:
        return self.reader.get_v2("entertainment_configuration")

    def v2_light(self, lid: str) -> dict[str, Any]:
        if lid not in self._rids:
            self._rids = {str(x["id_v1"]).rsplit("/", 1)[1]: str(x["id"]) for x in self.reader.get_v2("light")}
        return self.reader.get_v2("light", self._rids[lid])[0]

    def save(self, probe: str, doc: Mapping[str, Any]) -> None:
        text = json.dumps({"probe": probe, "bridge": B, "at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), **doc},
                          indent=1, sort_keys=True, default=str)
        assert not any(s and s.lower() in text.lower() for s in self.secrets), "a credential reached evidence"
        assert "/api/" not in text
        self.evidence.mkdir(parents=True, exist_ok=True)
        (self.evidence / f"{probe}.json").write_text(text + "\n")
        RESULTS["done"].append(probe)

    def _ent(self) -> dict[str, str]:  # v1 light id -> its entertainment service rid
        return {str(e["id_v1"]).rsplit("/", 1)[1]: e["id"] for e in self.reader.get_v2("entertainment")
                if str(e.get("id_v1", "")).startswith("/lights/")}

    @staticmethod
    def _body(name: str, services: list[str]) -> dict[str, Any]:
        # the bridge streams to entertainment SERVICES placed in `locations` (one per light, renderer = the light)
        return {"type": "entertainment_configuration", "metadata": {"name": name}, "configuration_type": "other",
                "locations": {"service_locations": [{"service": {"rid": s, "rtype": "entertainment"},
                                                     "positions": [{"x": 0.0, "y": 0.0, "z": 0.0}]} for s in services]}}

    def create(self, *lights: str, name: str) -> tuple[str, str | None, dict[int, str]]:
        for x in lights:
            self.ledger.touch(x, self.light)  # streaming to the configuration changes these lights
        ent = self._ent()
        e = self.ledger.intend("web", name)
        op = self.v2.execute(Plan(B, "probe:cfg", (Op(OpKind.create, Address(CFG, "$ref:cfg"),
                                                      self._body(name, [ent[x] for x in lights])),)),
                             principal="system:probe").ops[0]
        self.ledger.ack(e, op.addr.id, op.tag)
        by_rid = {v: k for k, v in ent.items()}
        chans = {int(ch["channel_id"]): by_rid[ch["members"][0]["service"]["rid"]]
                 for ch in self.status(op.addr.id).get("channels") or []}
        return op.addr.id, op.tag, chans

    def canary_create(self, light: str, services: list[str], name: str) -> str:
        """The canary's configuration: member light owed + name durable BEFORE the POST (an accepted start can switch
        the light on without a frame; a kill after the POST is found by name)."""
        self.ledger.touch(light, self.light)
        e = self.ledger.intend("canary", name)
        cid = self.canary.create(services, name)
        self.ledger.ack(e, cid)
        return cid

    def action(self, cid: str, tag: str | None, action: str) -> None:
        self.v2.execute(Plan(B, f"probe:{action}", (Op(OpKind.modify, Address(CFG, cid), {"action": action},
                                                       expect_tag=tag),)), principal="system:probe")

    def status(self, cid: str) -> dict[str, Any]:
        return next(c for c in self.configs() if c["id"] == cid)

    def stream(self) -> Dtls:
        if not self.web_psk:
            pytest.fail("streaming probes need HUE_BRIDGE_UI_CLIENTKEYFILE_<bridge> (--web-clientkey)", pytrace=False)
        return Dtls(self.ip, Path(_need(f"HUE_BRIDGE_UI_KEYFILE_{B}")).read_text().strip(), self.web_psk)

    def put_light(self, lid: str, body: Mapping[str, Any]) -> None:
        # a foreign rule may move the light between write and readback: recorded lost_race, judged by readback
        self.ledger.touch(lid, self.light)
        receipt = self.w.execute(Plan(B, "probe:light", (Op(OpKind.modify, Address(Class.lights, lid, ("state",)), dict(body),
                                                            expect_tag=None),)), principal="ace",
                                 allow=frozenset({OpOutcome.lost_race}))
        assert receipt.ops[0].outcome in (OpOutcome.ok, OpOutcome.lost_race)

    def restore(self, lid: str) -> bool:
        pre = self.ledger.lights[lid]
        self.put_light(lid, restore_state(pre))
        for _ in range(3):  # readback within 5 s, one retry at +2 s
            time.sleep(2.0)
            if signature_matches(pre, self.light(lid)):
                return True
        return False


def _need(name: str) -> str:
    v = os.environ.get(name)
    if not v:
        pytest.fail(f"probes need env {name}", pytrace=False)
    return v


def _application_id(r: Any, label: str) -> str:
    """2xx with `hue-application-id`, else the session stops before any write (never the identity `"None"`)."""
    app = r.headers.get("hue-application-id")
    if not (200 <= r.status_code < 300) or not app:
        pytest.fail(f"auth/v1 for {label}: HTTP {r.status_code}, hue-application-id {app!r}", pytrace=False)
    return str(app)


@pytest.fixture(scope="session")
def probe(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory) -> Iterator[Probe]:
    if request.config.getoption("--mode") != "acceptance" or (request.config.getoption("--bridge") or "").upper() != B:
        pytest.skip(f"live probes: --mode=acceptance --bridge={B}, coordinator only")
    allow = Allowlist.from_env()
    allow.check_effects(B)
    allow.check_test_destructive(B)
    ip = dict(x.split("@", 1) for x in _need("HUE_BRIDGE_UI_BRIDGES").split(","))[B]
    require_owner(ip, B)
    web, canary = Path(_need(f"HUE_BRIDGE_UI_KEYFILE_{B}")), Path(_need(f"HUE_BRIDGE_UI_CANARY_KEYFILE_{B}"))
    psk_file = os.environ.get(f"HUE_BRIDGE_UI_CLIENTKEYFILE_{B}")
    psk = Path(psk_file).read_text().strip() if psk_file else None
    port = int(os.environ.get("HUE_BRIDGE_UI_BRIDGE_PORT") or 443)
    ca = Path(os.environ.get("HUE_BRIDGE_UI_CA") or DEFAULT_CA)
    tmp = tmp_path_factory.mktemp("probes")
    root = os.environ.get("HUE_BRIDGE_UI_PROBE_EVIDENCE_DIR") or os.environ.get("HUE_BRIDGE_UI_RIG_STATE_DIR") or str(tmp)
    keys = {web.read_text().strip(): "web", canary.read_text().strip(): "canary"}
    px = RecordingProxy(B, ip, port, ca, make_reader(ip, B, web, ca=ca, port=port), keys, tmp / "proxy.jsonl")
    pp = make_pki(tmp / "proxy-pki", B)
    with serve_proxy(px, pp.leaf_cert, pp.leaf_key) as pport:
        durable = Path(root) / "v02a-p0"
        durable.mkdir(parents=True, exist_ok=True)
        w = BridgeWriter.open(ip, B, web, journal=durable / "journal" / "j.jsonl", db=durable / "state.db", allowlist=allow,
                              ca_path=ca, port=port, write_via=("127.0.0.1", pport, pp.ca))
        v2 = V2Writer.open(w, durable / "journal", durable / "state.db")
        reader = ReadOnlyBridgeClient(ip, B, web, ca_path=ca, port=port)
        ids: dict[str, str] = {}
        with httpx.Client(verify=bridge_ssl_context(ca), timeout=10) as c:
            for label, kf in (("web", web), ("canary", canary)):
                r = c.get(f"https://{ip}:{port}/auth/v1", headers={"hue-application-key": kf.read_text().strip()},
                          extensions={"sni_hostname": B.lower()})
                ids[label] = _application_id(r, label)
        recovery = durable / "recovery.json"
        ledger = Ledger.load(recovery, ids["web"]) if recovery.exists() else Ledger(recovery, ids["web"])
        p = Probe(w, v2, px, reader, CanaryV2(ip, B, canary, ca=ca, port=port), ip, ids["web"], ids["canary"],
                  tuple(keys) + ((psk,) if psk else ()), psk, durable, ledger)
        from tests.harness.effects_ui_recovery import recover_ui
        recover_ui(p)  # no-op without a product journal; refuses a live scratch container before the oracle writes
        from tests.harness.sequence_recovery import recover_sequences
        proxy_port = int(p.w._session._base.rsplit(":", 1)[1])
        recover_sequences(p.w, p.evidence.parent, via=("127.0.0.1", proxy_port,
            p.px.log_path.parent / "proxy-pki" / "test-root.pem"), proxy=p.px)
        if recovery.exists():
            recover_probe(p)  # a previous run's debts are paid (or refused) before this run owes anything
        try:
            yield p
        finally:
            try:
                recover_probe(p)
            finally:
                p.canary.close()
                v2.close()
                w.close()
                reader.close()


def _adopt_durable(p: Probe) -> None:
    """On EVERY recovery the ledger learns what the durable stores know: the writer claims late-landing creates, an
    intended name found on the bridge is claimed, every receipt-backed configuration joins (a raise never reached `ack`)."""
    p.v2.resolve_unknown()
    p.ledger.resolve(p.configs())
    known = {c["id"] for c in p.ledger.configs}
    for bridge, cls, cid, receipt_id in p.v2.store.created_rows():
        receipt = p.v2.store.receipt(receipt_id)
        if receipt is None:
            continue
        p.px.index.by[(bridge, Class(cls), cid)] = receipt  # the recording proxy explains our own cleanup writes
        if cid not in known:
            op = next(o for o in receipt.ops if o.addr.id == cid)
            p.ledger.ack(p.ledger.intend("web", "adopted"), cid, op.tag)
    p.canary.created = [c["id"] for c in p.ledger.configs if c["owner"] == "canary" and c["id"]]


def recover_probe(p: Probe) -> None:
    RESULTS["e9"] = False  # only THIS attempt's leftovers check may back a completion record
    _adopt_durable(p)
    from tests.harness.sequence_recovery import recover_sequences
    if any(p.evidence.parent.glob("sequence-*/journal.jsonl")):
        proxy_port = int(p.w._session._base.rsplit(":", 1)[1])
        recover_sequences(p.w, p.evidence.parent, via=("127.0.0.1", proxy_port,
            p.px.log_path.parent / "proxy-pki" / "test-root.pem"), proxy=p.px)
    _e9(p)
    if not RESULTS.get("e9"):
        raise RuntimeError("probe recovery incomplete; journal retained")


def ui_created_configs(state: Path) -> set[str]:
    """Configurations the scratch UI product created and has not seen deleted (its own `host_created` rows). Live
    A live run left one that the ledger never knew, and the leftovers check read clean; the leftovers check now
    counts these too."""
    db = state / "ui-product" / B / "receipts.db"
    if not db.exists():
        return set()
    from hue_bridge_ui.stream.journal import HostOpsStore
    store = HostOpsStore(db)
    try:
        return {cid for bridge, cls, cid, _ in store.created_rows() if bridge == B and cls == CFG.value}
    finally:
        store.close()


def _e9(p: Probe) -> None:
    """Every exit: pay the ledger (stop + delete every owed configuration, restore every owed light, read back; only
    that readback retires a debt). leftovers.json records it; the completion record needs `e9: true`."""
    rep: dict[str, Any] = {"stopped": [], "deleted": [], "lights": {}}
    app = {c["id"]: p.web_id if c["owner"] == "web" else p.canary_id for c in p.ledger.configs if c["id"]}

    def live_or_refuse() -> dict[str, dict[str, Any]]:
        """Re-read before EVERY destructive step and the restores: a taken-over owed configuration, an active one we
        never owed, or one with no streamer identity is foreign and nothing is written."""
        live = {c["id"]: c for c in p.configs()}
        for cid, c in live.items():
            if c.get("status") == "active" and (cid not in app or (c.get("active_streamer") or {}).get("rid") != app[cid]):
                raise RuntimeError("foreign streamer active; recovery retained without writes")
        return live
    live = live_or_refuse()
    for c in [c for c in p.ledger.configs if c["id"] in live]:
        cid, canary = c["id"], c["owner"] == "canary"
        live = live_or_refuse()
        if cid not in live:
            continue
        if live[cid].get("status") == "active":
            p.canary.action(cid, "stop") if canary else p.action(cid, c["tag"], "stop")
            rep["stopped"].append(cid)
        if canary:
            p.canary.delete(cid)
        else:
            p.v2.execute(Plan(B, "probe:gc", (Op(OpKind.delete, Address(CFG, cid), expect_tag=c["tag"]),)),
                         principal="system:probe", confirm=f"delete /clip/v2/resource/entertainment_configuration/{cid}")
        rep["deleted"].append(f"canary:{cid}" if canary else cid)
    live_or_refuse()
    rep["lights"] = dict(p.ledger.paid)  # earlier passes' verified restores stay; a light never owed is not written
    for lid, pre in list(p.ledger.lights.items()):
        live_or_refuse()  # per step: a streamer that took a light since the last restore stops the loop
        if not signature_matches(pre, p.light(lid)):
            p.restore(lid)
        final = p.light(lid)  # ONE readback decides, is recorded, and alone retires the debt
        ok = signature_matches(pre, final)
        rep["lights"][lid] = {"restored": ok, "pre": light_signature(pre), "readback": light_signature(final)}
        if ok:
            p.ledger.retire_light(lid, rep["lights"][lid])
    after = {c["id"] for c in p.configs()}
    mine = {c["id"] for c in p.ledger.configs if c["id"]}
    rep["configs_left"] = sorted(mine & after)
    p.ledger.retire_configs(mine - after)
    rep["ui_configs_left"] = sorted(ui_created_configs(p.evidence.parent) & after)
    rep["unresolved_intents"] = [c["name"] for c in p.ledger.configs if c["id"] is None]
    rep["active"] = [c["id"] for c in p.configs() if c.get("status") == "active"]
    rep["proxy_lines"] = len(p.px.lines)
    rep["proxy_unexplained"] = [ln.as_json() for ln in p.px.unexplained()]
    rep["e9"] = not rep["configs_left"] and not rep["ui_configs_left"] and not rep["unresolved_intents"] \
        and not rep["active"] \
        and not rep["proxy_unexplained"] and all(v["restored"] for v in rep["lights"].values())
    RESULTS["e9"] = rep["e9"]
    p.save("leftovers", rep)


def pytest_sessionfinish_record() -> None:
    """The coordinator's completion record (selection `probes`): every probe saved AND the leftovers check held. Called by the
    session hook in tests/e2e/conftest.py."""
    path = os.environ.get("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD")
    if not path or not RESULTS.get("e9") or not set(PROBE_IDS) <= set(RESULTS["done"]):
        return
    Path(path).write_text(json.dumps({"run": os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN"), "selection": "probes",
                                      "ids": sorted(set(PROBE_IDS)), "e9": True}))
    os.chmod(path, 0o600)


# ---------------------------------------------------------------------------------- probes
def test_p0_2_ids(probe: Probe) -> None:
    probe.save("ids", {"web_application_id": probe.web_id, "canary_application_id": probe.canary_id,
                        "web_clientkey": "staged" if probe.web_psk else "missing",
                        "canary_clientkey": "staged" if os.environ.get(f"HUE_BRIDGE_UI_CANARY_CLIENTKEYFILE_{B}")
                        else "none (the secret-store item carries no clientkey field)"})
    assert probe.web_id not in ("", "None") and probe.canary_id not in ("", "None") and probe.web_id != probe.canary_id


def test_p0_7_exclusivity(probe: Probe) -> None:
    groups = probe.reader.get_class("groups")
    hold = {lid: sorted([gid, g.get("type"), g.get("name")] for gid, g in groups.items()
                        if lid in (g.get("lights") or [])) for lid in (CLOSET_A, CLOSET_B)}
    rids = {probe.v2_light(x)["id"] for x in (CLOSET_A, CLOSET_B)}
    ent = sorted({c["id"] for c in probe.configs() for ls in c.get("light_services") or [] if ls.get("rid") in rids})
    exclusive = [g[0] for g in hold[CLOSET_A]] == ["90"] and [g[0] for g in hold[CLOSET_B]] == ["91"] and not ent
    probe.save("exclusivity", {"groups_holding": hold, "entertainment_configs_with_23_24": ent, "exclusive": exclusive})
    RESULTS["prerequisite_failed"] = None if exclusive else "exclusivity of lights 23/24"
    assert exclusive


def test_slot_free(probe: Probe) -> None:
    cfgs = probe.configs()
    active = [{"id": c["id"], "name": (c.get("metadata") or {}).get("name"), "active_streamer": c.get("active_streamer")}
              for c in cfgs if c.get("status") == "active"]
    probe.save("slot", {"configurations": [{"id": c["id"], "id_v1": c.get("id_v1"),
                                            "name": (c.get("metadata") or {}).get("name"), "status": c.get("status"),
                                            "type": c.get("configuration_type")} for c in cfgs], "active": active})
    if active:
        RESULTS["slot_busy"] = active
        pytest.fail(f"entertainment slot held by {active}: recorded; probes stop, no foreign streamer touched", pytrace=False)


def _slot_ok() -> None:  # a busy slot or a failed prerequisite stops every later mutating probe
    if RESULTS.get("slot_busy"):
        pytest.fail("slot busy (recorded in slot.json); no stream probes", pytrace=False)
    if RESULTS.get("prerequisite_failed"):
        pytest.fail(f"prerequisite failed: {RESULTS['prerequisite_failed']}; no mutating probes", pytrace=False)


def test_p0_1_dtls(probe: Probe) -> None:
    _slot_ok()
    import mbedtls
    cid, tag, chans = probe.create(LIGHT, name="ui probe 8")
    probe.action(cid, tag, "start")
    st = probe.status(cid)
    d = probe.stream()
    try:
        hs, ch = d.handshake(), next(c for c, lid in chans.items() if lid == LIGHT)
        sent, t0 = 0, time.monotonic()
        while (t := time.monotonic() - t0) < 10.0:
            d.send(huestream_frame(cid, sent, {ch: (0.3 + 0.03 * t, 0.3, 0.2 + 0.06 * t)}))
            sent += 1
            time.sleep(0.04)
        streamer = probe.status(cid).get("active_streamer") or {}
    finally:
        d.close()
    probe.action(cid, tag, "stop")
    restored = probe.restore(LIGHT)
    probe.save("dtls", {"python_mbedtls": mbedtls.__version__, "mbedtls": mbedtls.version.version,
                        "arch": os.uname().machine, "config": cid, "channels": {str(k): v for k, v in chans.items()},
                        "status_after_start": st.get("status"), "handshake_s": round(hs, 3), "frames_sent": sent,
                        "seconds": 10.0, "active_streamer": streamer,
                        "active_streamer_is_web": streamer.get("rid") == probe.web_id, "restored": restored})
    assert st.get("status") == "active" and streamer.get("rid") == probe.web_id and restored


def _palette(t: float) -> tuple[float, float, float]:  # period 4 s
    a = (math.sin(2 * math.pi * t / 4.0) + 1) / 2
    return (0.68 - 0.5 * a, 0.31 - 0.25 * a, 0.25 + 0.7 * a)


def test_p0_3_rest_follows_frames(probe: Probe) -> None:
    _slot_ok()
    cid, tag, chans = probe.create(LIGHT, name="ui probe 8 p3")
    probe.action(cid, tag, "start")
    d = probe.stream()
    v1: list[Any] = []
    v2: list[Any] = []
    try:
        d.handshake()
        ch = next(c for c, lid in chans.items() if lid == LIGHT)
        seq, t0, nxt, last = 0, time.monotonic(), 0.0, 0.0
        while (t := time.monotonic() - t0) < 60.0:
            if t - last >= 0.04:
                d.send(huestream_frame(cid, seq, {ch: _palette(t)}))
                seq, last = seq + 1, t
            if t >= nxt:
                nxt += 0.2
                for out in (v1, v2):
                    try:
                        if out is v1:
                            s = probe.light(LIGHT)
                            out.append([s.get("xy"), s.get("bri")])
                        else:
                            s = probe.v2_light(LIGHT)
                            out.append([(s.get("color") or {}).get("xy"), (s.get("dimming") or {}).get("brightness")])
                    except (BridgeError, httpx.HTTPError, StopIteration):
                        out.append(None)  # a sampler error counts as "not changed" (rest-follows-frames)
            time.sleep(0.005)
        frames = seq
    finally:
        d.close()
    probe.action(cid, tag, "stop")
    restored = probe.restore(LIGHT)

    def frac(xs: list[Any]) -> float:
        pairs = list(zip(xs, xs[1:], strict=False))
        return sum(1 for a, b in pairs if a is not None and b is not None and a != b) / max(1, len(pairs))
    f1, f2 = frac(v1), frac(v2)
    best = max(f1, f2)
    outcome = "A" if best >= 0.9 else "B" if best <= 0.1 else "partial"
    RESULTS["p0_3"] = outcome
    probe.save("rest-follows-frames", {"outcome": outcome, "v1_changed_fraction": round(f1, 4), "v2_changed_fraction": round(f2, 4),
                        "samples_v1": len(v1), "samples_v2": len(v2), "sampler_errors_v1": v1.count(None),
                        "sampler_errors_v2": v2.count(None), "frames_sent": frames, "first_v1": v1[:5],
                        "first_v2": v2[:5], "restored": restored,
                        "rule": "A >= 90 % pairs differ on v1 or v2; B <= 10 %; partial between (treated as B)"})
    assert restored


def test_p0_3b_sensor_31(probe: Probe) -> None:
    """observer B observer calibration: light 24 full on / off; sensor 31 light level per edge, 6 edges."""
    _slot_ok()  # a foreign streamer holds the slot: the run stops without writes
    edges = []
    for i in range(6):
        on = i % 2 == 0
        before = probe.reader.get_class(f"sensors/{SENSOR}")["state"]
        t0 = time.monotonic()
        probe.put_light(CLOSET_B, {"on": True, "bri": 254, "ct": 250, "transitiontime": 0} if on
                        else {"on": False, "transitiontime": 0})
        seen, latency = before, None
        while time.monotonic() - t0 < 30.0:
            time.sleep(0.5)
            s = probe.reader.get_class(f"sensors/{SENSOR}")["state"]
            if s.get("lightlevel") != before.get("lightlevel"):
                seen, latency = s, time.monotonic() - t0
                break
        edges.append({"edge": "on" if on else "off", "before": before.get("lightlevel"), "after": seen.get("lightlevel"),
                      "delta": None if latency is None else seen["lightlevel"] - before["lightlevel"],
                      "latency_s": None if latency is None else round(latency, 2)})
        time.sleep(8.0)
    restored = probe.restore(CLOSET_B)
    hit = [e for e in edges if e["latency_s"] is not None]
    probe.save("sensor-edges", {"sensor": SENSOR, "light": CLOSET_B, "edges": edges, "edges_seen": len(hit),
                         "max_latency_s": max((e["latency_s"] for e in hit), default=None),
                         "min_abs_delta": min((abs(e["delta"]) for e in hit), default=None), "restored": restored})
    assert restored


def test_p0_4_t_bridge(probe: Probe) -> None:
    _slot_ok()
    cid, tag, chans = probe.create(LIGHT, name="ui probe 8 p4")
    ch = next(iter(chans))
    times: list[float] = []
    for _ in range(5):
        probe.action(cid, tag, "start")
        d = probe.stream()
        try:
            d.handshake()
            for seq in range(50):
                d.send(huestream_frame(cid, seq, {ch: (0.4, 0.4, 0.5)}))
                time.sleep(0.04)
            t0 = time.monotonic()  # packets stop; the socket stays open
            while time.monotonic() - t0 < 60.0 and probe.status(cid).get("status") == "active":
                time.sleep(0.25)
            times.append(round(time.monotonic() - t0, 2))
        finally:
            d.close()
        if probe.status(cid).get("status") == "active":
            probe.action(cid, tag, "stop")
    restored = probe.restore(LIGHT)
    probe.save("bridge-latency", {"t_bridge_s": times, "min": min(times), "median": sorted(times)[len(times) // 2],
                        "max": max(times), "n": len(times), "poll_s": 0.25, "restored": restored})
    assert len(times) == 5 and max(times) < 60.0 and restored


def test_p0_5_second_streamer(probe: Probe) -> None:
    _slot_ok()
    cid, tag, chans = probe.create(LIGHT, name="ui probe 8 p5")
    probe.action(cid, tag, "start")
    ent, ch = probe._ent(), next(c for c, lid in chans.items() if lid == LIGHT)
    d, stop = probe.stream(), threading.Event()
    d.handshake()

    sent: list[int] = [0]
    died: list[BaseException] = []

    def keep_alive() -> None:  # an idle web stream would expire on its own and read as a takeover
        try:
            while not stop.is_set():
                d.send(huestream_frame(cid, sent[0], {ch: (0.4, 0.4, 0.5)}))
                sent[0] += 1
                stop.wait(0.04)
        except BaseException as e:  # noqa: BLE001  the probe judges it, not the thread
            died.append(e)
    sender = threading.Thread(target=keep_alive, daemon=True)
    sender.start()
    try:
        ccid = probe.canary_create(CLOSET_A, [ent[CLOSET_A]], f"Hue Bridge UI canary p5 {os.urandom(3).hex()}")
        before = sent[0]
        time.sleep(0.2)
        if died or not sender.is_alive() or sent[0] == before:  # the competing start needs a LIVE web stream
            pytest.fail(f"web stream not sending before the competing start: {died or 'sender idle'}", pytrace=False)
        code, out = probe.canary.action(ccid, "start")
        time.sleep(2.0)
        ours, theirs = probe.status(cid), probe.status(ccid)
    finally:
        stop.set()
        sender.join(2.0)
        d.close()
    if died:
        pytest.fail(f"web stream died during the competing start: {died[0]!r}", pytrace=False)
    branch = "refused" if ours.get("status") == "active" and theirs.get("status") != "active" else \
        "takeover" if ours.get("status") != "active" and theirs.get("status") == "active" else "other"
    probe.save("second-streamer", {"branch": branch, "canary_start_http": code,
                        "canary_start_errors": out.get("errors") if isinstance(out, dict) else out,
                        "ours_status": ours.get("status"), "ours_streamer": ours.get("active_streamer"),
                        "canary_status": theirs.get("status"), "canary_streamer": theirs.get("active_streamer")})
    assert branch in ("refused", "takeover")
