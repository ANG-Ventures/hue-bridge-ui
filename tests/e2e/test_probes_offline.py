"""Offline checks of the probes probe module: the HueStream v2 frame layout, and that the live probes never run
outside the coordinator's acceptance tier (they skip offline)."""

from __future__ import annotations

import os
import struct
import time
from collections.abc import Callable

import pytest

from tests.e2e.probes_effects import PROBE_IDS, huestream_frame
from tests.harness.ledger import Ledger
from tests.harness.coordinator import SELECTIONS

WAIT_CAP_S = 15.0  # an outcome a slow runner still produces; never a fixed sleep


def _wait_for(cond: Callable[[], bool], cap: float = WAIT_CAP_S) -> bool:
    """Poll until `cond()` holds or `cap` seconds pass; True when it held. A test waits for the outcome, not a time."""
    deadline = time.monotonic() + cap
    while not cond():
        if time.monotonic() > deadline:
            return False
        time.sleep(0.02)
    return True


CFG = "0d521b23-f55a-47cd-bf66-0de09f8318fb"


def test_frame_layout() -> None:
    f = huestream_frame(CFG, 300, {0: (0.5, 0.25, 1.0), 2: (0.0, 1.0, 0.0)})
    assert f[:9] == b"HueStream" and f[9:11] == b"\x02\x00"  # protocol name, version 2.0
    assert f[11] == 300 & 0xFF and f[12:14] == b"\x00\x00" and f[14] == 0x01 and f[15] == 0x00  # seq, xy+bri
    assert f[16:52] == CFG.encode()
    assert len(f) == 52 + 7 * 2
    assert struct.unpack(">BHHH", f[52:59]) == (0, 0x8000, 0x4000, 0xFFFF)
    assert struct.unpack(">BHHH", f[59:66]) == (2, 0, 0xFFFF, 0)


def test_probe_ids_are_the_selection_ids() -> None:
    assert set(PROBE_IDS) == set(SELECTIONS["probes"].ids)


def test_probe_recovery_preserves_foreign_streamer(tmp_path) -> None:
    from types import SimpleNamespace
    from tests.e2e.probes_effects import recover_probe

    led = Ledger(tmp_path / "recovery.json", "web", {"8": {"on": True}}, [{"owner": "web", "name": "n", "id": "ours", "tag": "tag"}])
    p = SimpleNamespace(evidence=tmp_path, ledger=led, web_id="web", canary_id="can", canary=SimpleNamespace(created=[]),
                        v2=SimpleNamespace(store=SimpleNamespace(created_rows=lambda: []), resolve_unknown=lambda: []),
                        px=SimpleNamespace(index=SimpleNamespace(by={})))
    p.configs = lambda: [{"id": "ours", "status": "active", "active_streamer": {"rid": "foreign"}}]
    p.action = lambda *args: pytest.fail("foreign streamer stopped")
    p.light = lambda lid: {"on": False}
    p.restore = lambda lid: pytest.fail("foreign stream overwritten")
    with pytest.raises(RuntimeError, match="foreign streamer"):
        recover_probe(p)


def test_probe_dtls_identity_is_username_not_application_id(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    from tests.e2e import probes_effects as p

    key = tmp_path / "web.key"
    key.write_text("test-username")
    monkeypatch.setenv(f"HUE_BRIDGE_UI_KEYFILE_{p.B}", str(key))
    monkeypatch.setattr(p, "Dtls", lambda ip, identity, psk: identity)
    obj = SimpleNamespace(ip="127.0.0.1", web_id="application-uuid", web_psk="test-psk")
    assert p.Probe.stream(obj) == "test-username"


def test_dtls_socket_has_a_receive_bound(monkeypatch) -> None:
    import sys
    from types import SimpleNamespace
    from tests.e2e.probes_effects import Dtls

    calls = []
    sock = SimpleNamespace(connect=lambda addr: None, settimeout=calls.append)
    conf = lambda **kwargs: None
    tls = SimpleNamespace(DTLSConfiguration=conf, DTLSVersion=SimpleNamespace(DTLSv1_2=1),
                          ClientContext=lambda _: SimpleNamespace(wrap_socket=lambda *a, **kw: sock))
    monkeypatch.setitem(sys.modules, "mbedtls", SimpleNamespace(tls=tls))
    Dtls("127.0.0.1", "username", "ab" * 16)
    assert calls and 0 < calls[0] <= 3


def test_dtls_handshake_resends_a_queued_flight_after_a_receive_timeout() -> None:
    """A measured dtls probe: the bridge never answered ClientHello #1 and python-mbedtls never resent it (the resend sits
    in its memory BIO behind WANT_READ). A receive timeout must re-enter the handshake AND push the queued flight."""
    from types import SimpleNamespace
    from tests.e2e.probes_effects import Dtls

    sent: list[bytes] = []
    out = bytearray()
    steps = iter([TimeoutError, "queue", None])

    def do_handshake() -> None:
        step = next(steps)
        if step is TimeoutError:
            raise TimeoutError("timed out")
        if step == "queue":
            out.extend(b"ClientHello#2")
            raise TimeoutError("timed out")

    buf = SimpleNamespace(peek_outgoing=lambda n: bytes(out[:n]), consume_outgoing=lambda n: out.__delitem__(slice(0, n)))
    raw = SimpleNamespace(send=lambda b: sent.append(b) or len(b))
    d = Dtls.__new__(Dtls)
    d._tls = SimpleNamespace(WantReadError=OSError, WantWriteError=OSError, HelloVerifyRequest=OSError)
    d.sock = SimpleNamespace(do_handshake=do_handshake, settimeout=lambda t: None, _buffer=buf, _socket=raw)
    d.handshake(timeout=5.0)
    assert sent == [b"ClientHello#2"] and not out


def test_dtls_handshake_survives_a_lost_first_flight_on_loopback() -> None:
    """The real library against `openssl s_server -dtls1_2` (PSK-AES128-GCM-SHA256) through a relay that drops the
    client's first datagram. Skips where python-mbedtls or openssl is absent (the rig executor venv has both)."""
    import shutil
    import socket
    import subprocess
    import threading

    pytest.importorskip("mbedtls")
    if not shutil.which("openssl"):
        pytest.skip("openssl absent")
    from tests.e2e.probes_effects import Dtls

    psk = "0123456789abcdef0123456789abcdef"
    probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    probe.bind(("127.0.0.1", 0))
    sport = probe.getsockname()[1]
    probe.close()
    srv = subprocess.Popen(["openssl", "s_server", "-dtls1_2", "-nocert", "-psk", psk, "-psk_identity", "ident",
                            "-cipher", "PSK-AES128-GCM-SHA256", "-accept", str(sport), "-4"],
                           stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT)
    out = bytearray()  # the server's output so far: "ACCEPT" once it is bound, then the payload

    def drain() -> None:
        assert srv.stdout is not None
        while chunk := os.read(srv.stdout.fileno(), 65536):
            out.extend(chunk)
    reader = threading.Thread(target=drain, daemon=True)
    reader.start()
    relay = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    relay.bind(("127.0.0.1", 0))
    relay.settimeout(0.2)
    up = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    up.connect(("127.0.0.1", sport))
    up.settimeout(0.2)
    seen: list[int] = []
    client: list[object] = []
    stop = threading.Event()

    def c2s() -> None:
        while not stop.is_set():
            try:
                data, addr = relay.recvfrom(65535)
            except TimeoutError:
                continue
            client[:] = [addr]
            seen.append(len(data))
            if len(seen) > 1:  # drop ClientHello #1
                up.send(data)

    def s2c() -> None:
        while not stop.is_set():
            try:
                data = up.recv(65535)
            except (TimeoutError, ConnectionRefusedError):
                continue
            relay.sendto(data, client[0])

    threads = [threading.Thread(target=f, daemon=True) for f in (c2s, s2c)]
    for t in threads:
        t.start()
    try:
        assert _wait_for(lambda: b"ACCEPT" in out or srv.poll() is not None), "s_server never bound"
        assert srv.poll() is None, bytes(out)
        d = Dtls("127.0.0.1", "ident", psk, port=relay.getsockname()[1])
        try:
            d.handshake()
            d.send(b"HueStream-loopback")
            # the relay keeps forwarding until the server has printed the payload (run 46882397955: a fixed 0.3 s
            # terminated the server on a slow runner before the payload reached it)
            arrived = _wait_for(lambda: b"HueStream-loopback" in out)
        finally:
            d.close()
    finally:
        stop.set()
        srv.terminate()
        srv.wait(timeout=5)
        reader.join(5)
        for t in threads:
            t.join(5)
        relay.close()
        up.close()
    assert len(seen) >= 2 and arrived and b"HueStream-loopback" in out, (seen, bytes(out))


def test_probe_ignores_bridge_entertainment_proxy_without_light(tmp_path) -> None:
    from types import SimpleNamespace
    from tests.e2e.probes_effects import Probe

    reader = SimpleNamespace(get_v2=lambda kind: [{"id": "bridge-proxy"}, {"id": "light-service", "id_v1": "/lights/8"}])
    class Created(Exception):
        pass

    def execute(plan, **kwargs):
        assert plan.ops[0].body["locations"]["service_locations"][0]["service"]["rid"] == "light-service"
        raise Created

    obj = SimpleNamespace(reader=reader, v2=SimpleNamespace(execute=execute), light=lambda lid: {"on": False},
                          ledger=Ledger(tmp_path / "recovery.json", "web"), _body=Probe._body)
    obj._ent = lambda: Probe._ent(obj)
    with pytest.raises(Created):
        Probe.create(obj, "8", name="probe")


def test_probe_sigkill_recovery_on_loopback(tmp_path, pki_dir) -> None:
    import json
    import os
    import subprocess
    import sys
    from pathlib import Path

    from tests._fixtures import DEV_BRIDGE
    from hue_bridge_ui.writer.writer import signature_matches
    from tests.compiler.conftest import offline_rule_bridge
    from tests.fakebridge import serve, synthetic_key

    web, canary = synthetic_key(), synthetic_key()
    fb = offline_rule_bridge(web, synthetic_key())
    fb.extra_keys[canary] = "canary"
    before = dict(fb.dump["lights"]["8"]["state"])
    for name, value in (("web.key", web), ("canary.key", canary)):
        (tmp_path / name).write_text(value)
    child = tmp_path / "kill_probe.py"
    child.write_text('''import os, signal, sys
from pathlib import Path
from hue_bridge_ui.core.address import Address
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.writer.allowlist import Allowlist
from tests._fixtures import DEV_BRIDGE as B
from hue_bridge_ui.writer.writer import BridgeWriter, Op, Plan
from hue_bridge_ui.writer.v2 import V2Writer, CFG
from tests.harness.coordinator import save
p=Path(sys.argv[1]); ca=Path(sys.argv[2]); port=int(sys.argv[3])
w=BridgeWriter.open("127.0.0.1", B, p/"web.key", journal=p/"v02a-p0/journal/j.jsonl", db=p/"v02a-p0/state.db", allowlist=Allowlist(frozenset({B}),frozenset({B}),frozenset({B})), ca_path=ca, port=port)
v=V2Writer.open(w,p/"v02a-p0/journal",p/"v02a-p0/state.db")
pre={lid: w.reader.get_class("lights/"+lid)["state"] for lid in ("8","23","24")}
from tests.fakebridge import FakeBridge
body={"type":"entertainment_configuration","metadata":{"name":"kill drill"},"configuration_type":"other","light_services":[{"rid":FakeBridge.light_rid("8"),"rtype":"light"}]}
op=v.execute(Plan(B,"drill",(Op(OpKind.create,Address(CFG,"$ref:cfg"),body),)),principal="ace").ops[0]
save(p/"v02a-p0/recovery.json",{"lights":pre,"configs":[{"owner":"web","name":"kill drill","id":op.addr.id,"tag":op.tag}],"web_id":sys.argv[4]})
v.execute(Plan(B,"start",(Op(OpKind.modify,op.addr,{"action":"start"},expect_tag=op.tag),)),principal="ace")
w.execute(Plan(B,"light",(Op(OpKind.modify,Address(__import__("hue_bridge_ui.core.address",fromlist=["Class"]).Class.lights,"8",("state",)),{"on":True,"bri":23},expect_tag=None),)),principal="ace")
os.kill(os.getpid(), signal.SIGKILL)
''')
    with serve(fb, pki_dir.leaf_cert, pki_dir.leaf_key) as port:
        env = {**os.environ, "PYTHONPATH": str(Path.cwd()), "HUE_BRIDGE_UI_BRIDGES": f"{DEV_BRIDGE}@127.0.0.1",
               "HUE_BRIDGE_UI_BRIDGE_PORT": str(port), "HUE_BRIDGE_UI_CA": str(pki_dir.ca),
               "HUE_BRIDGE_UI_WRITABLE_BRIDGES": DEV_BRIDGE, "HUE_BRIDGE_UI_TEST_DESTRUCTIVE_BRIDGES": DEV_BRIDGE,
               f"HUE_BRIDGE_UI_KEYFILE_{DEV_BRIDGE}": str(tmp_path / "web.key"),
               f"HUE_BRIDGE_UI_CANARY_KEYFILE_{DEV_BRIDGE}": str(tmp_path / "canary.key"),
               "HUE_BRIDGE_UI_RIG_STATE_DIR": str(tmp_path), "HUE_BRIDGE_UI_RIG_RESTORE_ONLY": "1",
               "HUE_BRIDGE_UI_RIG_RESTORE_RECORD": str(tmp_path / "restored.json"), "HUE_BRIDGE_UI_COORDINATOR_RUN": "drill"}
        run = subprocess.run([sys.executable, str(child), str(tmp_path), str(pki_dir.ca), str(port), fb.app_id(web)],
                             env=env, capture_output=True, text=True, timeout=20)
        assert run.returncode == -9, run.stderr
        assert fb.v2_configs and not signature_matches(before, fb.dump["lights"]["8"]["state"])
        restored = subprocess.run([sys.executable, "-m", "pytest", "-q", "tests/e2e/test_effects_rig_restore.py",
                                   "--mode=acceptance", f"--bridge={DEV_BRIDGE}"], env=env,
                                  capture_output=True, text=True, timeout=30)
        assert restored.returncode == 0, restored.stdout + restored.stderr
        assert json.loads((tmp_path / "restored.json").read_text())["e9"] is True
        assert not fb.v2_configs and signature_matches(before, fb.dump["lights"]["8"]["state"])
        assert not (tmp_path / "v02a-p0/recovery.json").exists()


# ---------------------------------------------------------------- review round 1
def _fake_probe(tmp_path, configs):
    from types import SimpleNamespace
    led = Ledger(tmp_path / "recovery.json", "web", {"8": {"on": False}}, [{"owner": "canary", "name": "n", "id": "gone", "tag": None}])
    p = SimpleNamespace(evidence=tmp_path, ledger=led, web_id="web", canary_id="can",
                        v2=SimpleNamespace(store=SimpleNamespace(created_rows=lambda: []), resolve_unknown=lambda: []),
                        px=SimpleNamespace(lines=[], unexplained=lambda: [], index=SimpleNamespace(by={})))
    p.canary = SimpleNamespace(created=["gone"], deleted=[], action=lambda *a: pytest.fail("stopped an absent config"))
    p.canary.delete = lambda cid: p.canary.deleted.append(cid)
    p.configs = lambda: list(configs)
    p.light = lambda lid: {"on": False}
    p.restore = lambda lid: True
    p.save = lambda name, doc: None
    return p


def test_e9_canary_already_deleted_is_idempotent(tmp_path, monkeypatch) -> None:
    from tests.e2e import probes_effects as pe
    monkeypatch.setattr(pe, "signature_matches", lambda a, b: True)
    monkeypatch.setattr(pe, "light_signature", lambda s: s)
    p = _fake_probe(tmp_path, [])
    pe._e9(p)
    assert p.canary.deleted == [] and p.ledger.configs == [] and pe.RESULTS["e9"] is True


def test_recovery_clears_a_stale_e9_before_it_can_refuse(tmp_path, monkeypatch) -> None:
    from tests.e2e import probes_effects as pe
    monkeypatch.setitem(pe.RESULTS, "e9", True)
    monkeypatch.setitem(pe.RESULTS, "done", list(pe.PROBE_IDS))
    p = _fake_probe(tmp_path, [{"id": "x", "status": "active", "active_streamer": {"rid": "foreign"}}])
    with pytest.raises(RuntimeError, match="foreign streamer"):
        pe.recover_probe(p)
    rec = tmp_path / "completion.json"
    monkeypatch.setenv("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD", str(rec))
    pe.pytest_sessionfinish_record()
    assert not rec.exists()


def test_sensor_probe_stops_on_a_busy_slot(monkeypatch) -> None:
    from types import SimpleNamespace
    from tests.e2e import probes_effects as pe
    monkeypatch.setitem(pe.RESULTS, "slot_busy", [{"id": "foreign"}])
    p = SimpleNamespace(put_light=lambda *a: pytest.fail("light 24 written while the slot is foreign"))
    with pytest.raises(pytest.fail.Exception, match="slot busy"):
        pe.test_p0_3b_sensor_31(p)


def test_no_probe_puts_a_credential_in_a_subprocess_argv() -> None:
    """The one-shot openssl s_client leg (evidence dtls-openssl.txt) passed the clientkey and the API
    key in argv, readable from /proc on the rig. It is not part of the suite; no probe spawns a credential CLI."""
    import inspect
    from tests.e2e import probes_effects as pe
    src = inspect.getsource(pe)
    assert "subprocess" not in src and "-psk" not in src


# ---------------------------------------------------------------- review round 2
def _probe2(tmp_path, configs, *, ours=(), created_rows=(), pending=(), lights=None):
    from types import SimpleNamespace
    calls: list = []
    receipts = {rid: SimpleNamespace(ops=[SimpleNamespace(addr=SimpleNamespace(id=cid), tag="tag-x")])
                for _, _, cid, rid in created_rows}
    store = SimpleNamespace(created_rows=lambda: list(created_rows), receipt=lambda rid: receipts.get(rid))
    led = Ledger(tmp_path / "recovery.json", "web", {"8": {"on": False}},
                 [{"owner": "web", "name": "n", "id": cid, "tag": tag} for cid, tag in ours]
                 + [{"owner": "canary", "name": n, "id": None, "tag": None} for n in pending])
    p = SimpleNamespace(evidence=tmp_path, ledger=led, web_id="web", canary_id="can", calls=calls,
                        px=SimpleNamespace(lines=[], unexplained=lambda: [], index=SimpleNamespace(by={})),
                        v2=SimpleNamespace(store=store, resolve_unknown=lambda: [],
                                           execute=lambda plan, **kw: calls.append(("v2", plan.ops[0]))))
    p.canary = SimpleNamespace(created=[], action=lambda *a: calls.append(("canary-stop", a)))
    p.canary.delete = lambda cid: calls.append(("canary-delete", cid))
    def deleted() -> set:
        return {c[1] for c in calls if c[0] == "canary-delete"} | {c[1].addr.id for c in calls if c[0] == "v2"
                                                                   and c[1].kind.value == "delete"}
    p.configs = lambda: [c for c in configs if c["id"] not in deleted()]
    seq = iter(lights or [])
    p.light = lambda lid: next(seq, {"on": False})
    p.restore = lambda lid: True
    p.action = lambda cid, tag, a: calls.append(("action", cid, a))
    p.save = lambda name, doc: calls.append(("save", name, doc))
    return p


def _sig(monkeypatch):
    from tests.e2e import probes_effects as pe
    monkeypatch.setattr(pe, "signature_matches", lambda a, b: a == b)
    monkeypatch.setattr(pe, "light_signature", lambda s: s)
    return pe


def test_recovery_adopts_settled_creates_not_in_ours(tmp_path, monkeypatch) -> None:
    pe = _sig(monkeypatch)
    c1 = "5d431189-e4ed-4a24-b9be-8cd7e82a162f"
    p = _probe2(tmp_path, [{"id": c1, "status": "inactive"}],
                created_rows=[(pe.B, "entertainment_configuration", c1, "rc_1")])
    pe.recover_probe(p)
    assert any(c[0] == "v2" and c[1].addr.id == c1 for c in p.calls)  # deleted, not orphaned


def test_recovery_adopts_a_canary_created_before_its_checkpoint(tmp_path, monkeypatch) -> None:
    pe = _sig(monkeypatch)
    p = _probe2(tmp_path, [{"id": "k1", "status": "inactive", "metadata": {"name": "Hue Bridge UI canary p5 ab12cd"}}],
                pending=["Hue Bridge UI canary p5 ab12cd"])
    pe.recover_probe(p)
    assert ("canary-delete", "k1") in p.calls


def test_e9_refuses_cleanup_if_a_foreign_streamer_took_over(tmp_path, monkeypatch) -> None:
    pe = _sig(monkeypatch)
    p = _probe2(tmp_path, [{"id": "o1", "status": "active", "active_streamer": {"rid": "foreign"}}],
                ours=[("o1", "tag-x")])
    with pytest.raises(RuntimeError, match="foreign streamer"):
        pe._e9(p)
    assert not [c for c in p.calls if c[0] in ("action", "v2")]


def test_e9_restored_comes_from_the_recorded_readback(tmp_path, monkeypatch) -> None:
    pe = _sig(monkeypatch)
    p = _probe2(tmp_path, [], lights=[{"on": False}, {"on": True}, {"on": True}])
    pe._e9(p)
    (doc,) = [c[2] for c in p.calls if c[0] == "save"]
    row = doc["lights"]["8"]
    assert row["restored"] is (row["readback"] == row["pre"])  # one snapshot decides and is recorded
    assert doc["e9"] is row["restored"]


# ---------------------------------------------------------------- review round 3
def test_e9_refuses_cleanup_if_a_canary_config_was_taken_over(tmp_path, monkeypatch) -> None:
    """an active canary configuration streamed by a third application is not ours to stop."""
    pe = _sig(monkeypatch)
    p = _probe2(tmp_path, [{"id": "k1", "status": "active", "active_streamer": {"rid": "foreign"}}])
    p.ledger.ack(p.ledger.intend("canary", "n"), "k1")
    with pytest.raises(RuntimeError, match="foreign streamer"):
        pe._e9(p)
    assert not [c for c in p.calls if c[0] in ("canary-stop", "canary-delete", "action", "v2")]


def test_e9_final_readback_covers_configs_deleted_this_pass(tmp_path, monkeypatch) -> None:
    """a DELETE acked (dropped from `canary.created`) whose configuration is still listed fails leftovers."""
    pe = _sig(monkeypatch)
    p = _probe2(tmp_path, [{"id": "k1", "status": "inactive"}])
    p.ledger.ack(p.ledger.intend("canary", "n"), "k1")
    p.configs = lambda: [{"id": "k1", "status": "inactive"}]  # the bridge still shows it after the ack
    pe._e9(p)
    (doc,) = [c[2] for c in p.calls if c[0] == "save"]
    assert doc["configs_left"] == ["k1"] and doc["e9"] is False


def test_e9_restores_only_touched_lights(tmp_path, monkeypatch) -> None:
    """a light pre-read but never written is not written back."""
    pe = _sig(monkeypatch)
    p = _probe2(tmp_path, [])  # 24 pre-read by an older run's shape but never owed: not in the ledger
    p.light = lambda lid: {"on": True} if lid == "24" else {"on": False}  # an automation moved 24
    p.restore = lambda lid: p.calls.append(("restore", lid)) or True
    pe._e9(p)
    assert ("restore", "24") not in p.calls
    (doc,) = [c[2] for c in p.calls if c[0] == "save"]
    assert set(doc["lights"]) == {"8"} and doc["e9"] is True


def test_light_writes_mark_the_light_touched_before_the_write(tmp_path) -> None:
    from types import SimpleNamespace
    from tests.e2e import probes_effects as pe
    seen: list = []
    p = SimpleNamespace(ledger=Ledger(tmp_path / "recovery.json", "web"), light=lambda lid: {"on": False})

    def execute(plan, **kw):
        seen.append(("write", dict(p.ledger.lights), (tmp_path / "recovery.json").exists()))
        return SimpleNamespace(ops=[SimpleNamespace(outcome=pe.OpOutcome.ok)])
    p.w = SimpleNamespace(execute=execute)
    pe.Probe.put_light(p, "24", {"on": True})
    assert seen == [("write", {"24": {"on": False}}, True)]


def test_completion_record_follows_the_final_session_status(tmp_path, monkeypatch) -> None:
    """pytest passed, the acceptance gate failed it: no completion record."""
    import sys
    from types import SimpleNamespace
    from tests.e2e import conftest as cf
    called: list = []
    monkeypatch.setitem(sys.modules, "tests.e2e.probes_effects",
                        SimpleNamespace(pytest_sessionfinish_record=lambda: called.append(1)))
    monkeypatch.setattr(cf, "RESULTS", {"canaries": {}})
    session = SimpleNamespace(exitstatus=0, config=SimpleNamespace(getoption=lambda k: "acceptance"))
    cf.pytest_sessionfinish(session, 0)
    assert session.exitstatus != 0 and called == []


def test_p0_5_keeps_the_web_stream_alive_during_the_competing_start(tmp_path, monkeypatch) -> None:
    """the canary's start is judged while hue_bridge_ui#web is still sending frames."""
    import threading
    import time as _t
    from types import SimpleNamespace
    from tests.e2e import probes_effects as pe
    monkeypatch.setitem(pe.RESULTS, "slot_busy", None)
    nap = _t.sleep
    monkeypatch.setattr(pe.time, "sleep", lambda s: nap(min(s, 0.05)))
    sent: list[float] = []
    state = {"open": False}

    class D:
        def handshake(self):
            state["open"] = True
            return 0.1

        def send(self, data):
            sent.append(_t.monotonic())

        def close(self):
            state["open"] = False
    during: list = []

    def canary_action(cid, a):
        n = len(sent)
        nap(0.2)
        during.append((state["open"], len(sent) > n))
        return 200, {"errors": []}
    statuses = {"o": {"status": "active", "active_streamer": {"rid": "web"}}, "k": {"status": "inactive"}}
    p = SimpleNamespace(create=lambda *a, **k: ("o", "t", {0: "8"}), action=lambda *a: None,
                        ledger=Ledger(tmp_path / "recovery.json", "web"), light=lambda lid: {"on": False},
                        stream=lambda: D(), status=lambda cid: statuses[cid],
                        _ent=lambda: {"23": "e8"},
                        canary=SimpleNamespace(create=lambda ents, name: "k", action=canary_action),
                        save=lambda *a: None)
    p.canary_create = lambda *a: pe.Probe.canary_create(p, *a)
    pe.test_p0_5_second_streamer(p)
    assert during == [(True, True)] and state["open"] is False


# ---------------------------------------------------------------- consolidation pass
def _ledger_probe(tmp_path, configs, *, created_rows=(), lights=None):
    """A Probe stand-in over a REAL Ledger: `calls` records every write the harness issues."""
    from types import SimpleNamespace
    calls: list = []
    receipts = {rid: SimpleNamespace(ops=[SimpleNamespace(addr=SimpleNamespace(id=cid), tag="tag-x")])
                for _, _, cid, rid in created_rows}
    store = SimpleNamespace(created_rows=lambda: list(created_rows), receipt=lambda rid: receipts.get(rid))
    state = dict(lights or {})
    p = SimpleNamespace(evidence=tmp_path, web_id="web", canary_id="can", calls=calls,
                        ledger=Ledger(tmp_path / "recovery.json", "web"),
                        px=SimpleNamespace(lines=[], unexplained=lambda: [], index=SimpleNamespace(by={})),
                        v2=SimpleNamespace(store=store, resolve_unknown=lambda: calls.append(("resolve_unknown",)) or [],
                                           execute=lambda plan, **kw: calls.append(("v2", plan.ops[0]))))
    p.canary = SimpleNamespace(created=[], action=lambda *a: calls.append(("canary-stop", a)))
    p.canary.delete = lambda cid: calls.append(("canary-delete", cid))

    def deleted() -> set:
        return {c[1] for c in calls if c[0] == "canary-delete"} | {c[1].addr.id for c in calls if c[0] == "v2"
                                                                   and c[1].kind.value == "delete"}
    p.configs = lambda: [c for c in configs if c["id"] not in deleted()]
    p.light = lambda lid: dict(state.get(lid, {"on": False}))
    p.restore = lambda lid: calls.append(("restore", lid)) or state.__setitem__(lid, p.ledger.lights[lid]) or True
    p.action = lambda cid, tag, a: calls.append(("action", cid, a))
    p.save = lambda name, doc: calls.append(("save", name, doc))
    return p


def test_ledger_is_durable_before_the_write_and_retired_only_on_a_verified_readback(tmp_path) -> None:
    """One obligation record: a light's pre-read lands in recovery.json before the write; a configuration's name
    before its POST, its id after the ack; nothing leaves the file until a readback proves it."""
    import json
    led = Ledger(tmp_path / "recovery.json", "web")
    led.touch("24", lambda lid: {"on": False})
    saved = json.loads((tmp_path / "recovery.json").read_text())
    assert saved["lights"] == {"24": {"on": False}} and saved["web_id"] == "web"
    e = led.intend("canary", "Hue Bridge UI canary p5 abc")
    assert json.loads((tmp_path / "recovery.json").read_text())["configs"] == [
        {"owner": "canary", "name": "Hue Bridge UI canary p5 abc", "id": None, "tag": None}]
    led.ack(e, "k1")
    again = Ledger.load(tmp_path / "recovery.json", "web")
    assert again.configs == [{"owner": "canary", "name": "Hue Bridge UI canary p5 abc", "id": "k1", "tag": None}]
    assert again.lights == {"24": {"on": False}}
    with pytest.raises(RuntimeError, match="identity"):
        Ledger.load(tmp_path / "recovery.json", "someone-else")


def test_e9_retires_a_light_obligation_once_its_readback_matches(tmp_path, monkeypatch) -> None:
    """After a successful leftovers check the light is no longer an obligation: a later recovery
    (adoption, teardown, the next run's fixture) does not write it back over an intervening change."""
    pe = _sig(monkeypatch)
    p = _ledger_probe(tmp_path, [], lights={"8": {"on": True}})
    p.ledger.touch("8", lambda lid: {"on": False})
    pe._e9(p)
    assert ("restore", "8") in p.calls and p.ledger.lights == {} and pe.RESULTS["e9"] is True
    p.light = lambda lid: {"on": True}  # someone turns it on after the run restored it
    p.calls.clear()
    pe._e9(p)
    assert ("restore", "8") not in p.calls and pe.RESULTS["e9"] is True


def test_e9_retires_a_configuration_only_when_the_final_readback_shows_it_gone(tmp_path, monkeypatch) -> None:
    pe = _sig(monkeypatch)
    p = _ledger_probe(tmp_path, [{"id": "k1", "status": "inactive"}])
    p.canary.created.append("k1")
    p.ledger.ack(p.ledger.intend("canary", "n"), "k1")
    p.configs = lambda: [{"id": "k1", "status": "inactive"}]  # the DELETE is acked, the bridge still lists it
    pe._e9(p)
    assert p.ledger.configs and pe.RESULTS["e9"] is False
    (doc,) = [c[2] for c in p.calls if c[0] == "save"]
    assert doc["configs_left"] == ["k1"]


def test_canary_configuration_marks_its_member_light_touched_before_the_post(tmp_path, monkeypatch) -> None:
    """An accepted canary start can switch light 23 on without a frame; the restore
    obligation for 23 is durable before the canary's POST."""
    from types import SimpleNamespace
    from tests.e2e.probes_effects import Probe
    seen: list = []
    led = Ledger(tmp_path / "recovery.json", "web")
    p = SimpleNamespace(ledger=led, light=lambda lid: {"on": False},
                        canary=SimpleNamespace(create=lambda ents, name: seen.append(("post", dict(led.lights),
                                                                                     [dict(c) for c in led.configs]))
                                               or "k1"))
    cid = Probe.canary_create(p, "23", ["e23"], "Hue Bridge UI canary p5 x")
    assert cid == "k1"
    assert seen == [("post", {"23": {"on": False}}, [{"owner": "canary", "name": "Hue Bridge UI canary p5 x", "id": None,
                                                     "tag": None}])]
    assert led.configs[0]["id"] == "k1"


def test_recovery_resolves_unknown_creates_before_collecting_the_cleanup_set(tmp_path, monkeypatch) -> None:
    """a timed-out POST that landed after inline settlement is claimed first, so its configuration is
    in the cleanup set (and found by its recorded name even before the writer claims it)."""
    pe = _sig(monkeypatch)
    from hue_bridge_ui.core.tag import tag_for
    cid, tag = "5d431189-e4ed-4a24-b9be-8cd7e82a162f", tag_for("rc_0000000000000001", 0)
    p = _ledger_probe(tmp_path, [{"id": cid, "status": "inactive", "metadata": {"name": f"Hue Bridge UI probe 8 {tag}"}}])
    p.ledger.intend("web", "Hue Bridge UI probe 8")  # the POST raised; the harness never saw an id
    pe.recover_probe(p)
    assert p.calls[0] == ("resolve_unknown",)
    assert any(c[0] == "v2" and c[1].addr.id == cid and c[1].expect_tag == tag for c in p.calls)
    assert p.ledger.configs == [] and pe.RESULTS["e9"] is True


def test_p0_5_fails_when_the_web_sender_dies_before_the_competing_start(tmp_path, monkeypatch) -> None:
    """the sender thread's OSError is the probe's failure, never a `takeover` verdict."""
    import time as _t
    from types import SimpleNamespace
    from tests.e2e import probes_effects as pe
    monkeypatch.setitem(pe.RESULTS, "slot_busy", None)
    nap = _t.sleep
    monkeypatch.setattr(pe.time, "sleep", lambda s: nap(min(s, 0.05)))

    class D:
        def handshake(self):
            return 0.1

        def send(self, data):
            raise OSError("stream reset")

        def close(self):
            pass
    started: list = []
    p = SimpleNamespace(create=lambda *a, **k: ("o", "t", {0: "8"}), action=lambda *a: None,
                        ledger=Ledger(tmp_path / "recovery.json", "web"), stream=lambda: D(),
                        status=lambda cid: {"status": "inactive"}, light=lambda lid: {"on": False},
                        _ent=lambda: {"23": "e8"},
                        canary=SimpleNamespace(create=lambda ents, name: "k", action=lambda *a: started.append(a)),
                        save=lambda *a: None)
    p.canary_create = lambda *a: pe.Probe.canary_create(p, *a)
    with pytest.raises(pytest.fail.Exception, match="web stream"):
        pe.test_p0_5_second_streamer(p)
    assert started == []  # no competing start was issued over a dead stream


def test_ledger_retiring_the_last_obligation_fsyncs_the_directory(tmp_path, monkeypatch) -> None:
    """the unlink that retires the final obligation is durable (parent directory fsynced)."""
    import os
    synced: list = []
    real = os.fsync
    led = Ledger(tmp_path / "recovery.json", "web")
    led.touch("24", lambda lid: {"on": False})
    monkeypatch.setattr(os, "fsync", lambda fd: synced.append(os.readlink(f"/proc/self/fd/{fd}")
                                                               if os.path.exists("/proc/self/fd") else fd) or real(fd))
    led.retire_light("24", {"restored": True})
    assert not (tmp_path / "recovery.json").exists() and synced


def test_e9_refuses_an_active_configuration_with_no_streamer_identity(tmp_path, monkeypatch) -> None:
    """an active configuration we never owed, with `active_streamer` absent, is foreign (fail closed)."""
    pe = _sig(monkeypatch)
    p = _ledger_probe(tmp_path, [{"id": "foreign", "status": "active"}], lights={"8": {"on": True}})
    p.ledger.touch("8", lambda lid: {"on": False})
    with pytest.raises(RuntimeError, match="foreign streamer"):
        pe._e9(p)
    assert ("restore", "8") not in p.calls


def test_e9_keeps_an_unresolved_create_intent_as_an_obligation(tmp_path, monkeypatch) -> None:
    """a configuration intent with no id (its POST neither acked nor found) is still owed: leftovers is false
    and the intent stays in the ledger."""
    pe = _sig(monkeypatch)
    p = _ledger_probe(tmp_path, [])
    p.ledger.intend("web", "Hue Bridge UI probe 8 late")
    pe._e9(p)
    assert pe.RESULTS["e9"] is False and p.ledger.configs and p.ledger.configs[0]["id"] is None


def test_e9_rechecks_the_stream_holder_before_each_destructive_step(tmp_path, monkeypatch) -> None:
    """a configuration taken over while an earlier one is being deleted is not deleted; nothing more
    is written and the obligations stay."""
    pe = _sig(monkeypatch)
    a, b = "5d431189-e4ed-4a24-b9be-8cd7e82a162a", "5d431189-e4ed-4a24-b9be-8cd7e82a162b"
    configs = [{"id": a, "status": "inactive"}, {"id": b, "status": "inactive"}]
    p = _ledger_probe(tmp_path, configs)
    p.ledger.ack(p.ledger.intend("web", "a"), a, "t")
    p.ledger.ack(p.ledger.intend("web", "b"), b, "t")
    real_execute = p.v2.execute

    def execute(plan, **kw):  # the canary takes b over while a is being deleted
        configs[1].update({"status": "active", "active_streamer": {"rid": "someone"}})
        return real_execute(plan, **kw)
    p.v2.execute = execute
    with pytest.raises(RuntimeError, match="foreign streamer"):
        pe._e9(p)
    deleted = [c[1].addr.id for c in p.calls if c[0] == "v2" and c[1].kind.value == "delete"]
    assert deleted == [a] and [c["id"] for c in p.ledger.configs] == [a, b]


def test_e9_evidence_keeps_the_lights_restored_by_an_earlier_pass(tmp_path, monkeypatch) -> None:
    """a later recovery pass (adoption runs three) reports the lights an earlier pass restored and
    verified, instead of `lights: {}`."""
    pe = _sig(monkeypatch)
    p = _ledger_probe(tmp_path, [], lights={"8": {"on": True}})
    p.ledger.touch("8", lambda lid: {"on": False})
    pe._e9(p)
    pe._e9(p)
    docs = [c[2] for c in p.calls if c[0] == "save"]
    assert len(docs) == 2 and docs[1]["lights"]["8"]["restored"] is True and docs[1]["e9"] is True


def test_probe_fixture_refuses_an_auth_answer_without_an_application_id(tmp_path, monkeypatch) -> None:
    """`/auth/v1` without `hue-application-id` (or non-2xx) stops the session before any write."""
    from types import SimpleNamespace
    from tests.e2e import probes_effects as pe
    r = SimpleNamespace(status_code=503, headers={})
    with pytest.raises(pytest.fail.Exception, match="auth/v1"):
        pe._application_id(r, "web")
    ok = SimpleNamespace(status_code=200, headers={"hue-application-id": "abc"})
    assert pe._application_id(ok, "web") == "abc"


def test_failed_exclusivity_blocks_the_mutating_probes(monkeypatch) -> None:
    """exclusivity failing persists as a prerequisite failure that `_slot_ok` honours."""
    from types import SimpleNamespace
    from tests.e2e import probes_effects as pe
    monkeypatch.setitem(pe.RESULTS, "slot_busy", None)
    monkeypatch.setitem(pe.RESULTS, "prerequisite_failed", None)
    p = SimpleNamespace(reader=SimpleNamespace(get_class=lambda k: {"90": {"lights": ["23"], "type": "Room", "name": "a"},
                                                                     "91": {"lights": ["24", "23"], "type": "Room", "name": "b"}}),
                        v2_light=lambda x: {"id": f"r{x}"}, configs=lambda: [], save=lambda *a: None)
    with pytest.raises(AssertionError):
        pe.test_p0_7_exclusivity(p)
    with pytest.raises(pytest.fail.Exception, match="exclusiv"):
        pe._slot_ok()


# ---------------------------------------------------------------- invariants (red first)
def test_e9_restore_loop_rechecks_the_stream_holder_before_every_light(tmp_path, monkeypatch) -> None:
    """A foreign streamer that goes active between two light restores stops the loop: no write after it."""
    pe = _sig(monkeypatch)
    p = _ledger_probe(tmp_path, [], lights={"8": {"on": True}, "23": {"on": True}})
    p.ledger.touch("8", lambda lid: {"on": False})
    p.ledger.touch("23", lambda lid: {"on": False})
    real = p.restore

    def restore(lid):
        out = real(lid)
        p.configs = lambda: [{"id": "tv", "status": "active", "active_streamer": {"rid": "sync-box"}}]
        return out
    p.restore = restore
    with pytest.raises(RuntimeError, match="foreign streamer"):
        pe._e9(p)
    assert [c for c in p.calls if c[0] == "restore"] == [("restore", "8")]
    assert "23" in p.ledger.lights  # still owed: retained for the next recovery


def test_ledger_resolve_refuses_an_ambiguous_name_match(tmp_path) -> None:
    """An intended name with two live configurations of that name claims neither (and refuses loudly)."""
    led = Ledger(tmp_path / "recovery.json", "web")
    e = led.intend("canary", "Hue Bridge UI canary p5 abc")
    live = [{"id": "c1", "metadata": {"name": "Hue Bridge UI canary p5 abc"}},
            {"id": "c2", "metadata": {"name": "Hue Bridge UI canary p5 abc"}}]
    with pytest.raises(RuntimeError, match="ambiguous"):
        led.resolve(live)
    assert e["id"] is None and Ledger.load(tmp_path / "recovery.json", "web").configs[0]["id"] is None


def test_a5_watch_books_the_bridge_commit_of_a_dropped_stream_not_as_foreign() -> None:
    """Seen live: when the bridge drops our stream it writes the last frame into the members' REST state with no
    Hue Bridge UI line; 8 of 10 dtls-drop (b)/(c) runs were discarded for it. Inside a declared drop window an xy+on change is a
    stream commit (recorded); outside the window, or any other change, stays a foreign (discarding) change."""
    import threading
    from types import SimpleNamespace

    from tests.e2e.test_effects_stream import Watch

    state = {"8": {"on": True, "bri": 150, "colormode": "xy", "xy": [0.3, 0.35], "ct": 276},
             "23": {"on": True, "bri": 120, "colormode": "ct", "ct": 330},
             "24": {"on": False, "bri": 128, "colormode": "xy", "xy": [0.448, 0.4047], "ct": 350}}
    lock = threading.Lock()

    def light(lid: str) -> dict:
        with lock:
            return dict(state[lid])
    w = Watch(SimpleNamespace(light=light, px=SimpleNamespace(lines=[])))  # type: ignore[arg-type]
    try:
        w.drop_open()
        with lock:  # the bridge's commit of our last palette frame on 23
            state["23"] = {"on": True, "bri": 212, "colormode": "xy", "xy": [0.1692, 0.6685], "ct": 153}
        assert _wait_for(lambda: bool(w.stream_commits or w.foreign))  # the 1 Hz sampler has seen it
        w.drop_close()
        assert [c["light"] for c in w.stream_commits] == ["23"] and w.foreign == []
        with lock:  # inside the grace, but a ct change is no stream frame
            state["24"] = {"on": True, "bri": 254, "colormode": "ct", "ct": 300}
        assert _wait_for(lambda: bool(w.foreign))
        assert [f["light"] for f in w.foreign] == ["24"]
        w.drop_windows[-1] = [0.0, 1.0]  # long past: an xy change now is foreign
        with lock:
            state["8"] = {"on": True, "bri": 41, "colormode": "xy", "xy": [0.57, 0.37], "ct": 153}
        assert _wait_for(lambda: len(w.foreign) + len(w.stream_commits) >= 3)
        assert [f["light"] for f in w.foreign] == ["24", "8"] and len(w.stream_commits) == 1
    finally:
        w.stop()


def test_effects_stream_evidence_and_certification_shape() -> None:
    """evidence files of a replacement rep never collide with the next parameter
    group's, and the completion record needs every expected scenario, not only the ones that ran."""
    import tests.e2e.test_effects_stream as t
    assert t.STRIDE == t.REPS + t.EXTRA
    for groups in (2, 3, len(t.BOUNDARIES)):
        files = [g * t.STRIDE + rep for g in range(groups) for rep in range(1, t.REPS + t.EXTRA + 1)]
        assert len(files) == len(set(files))
    assert len(t.EXPECTED_CASES) == 16 and "test_a1_to_a4[candle]" in t.EXPECTED_CASES


def test_a2_nonmember_movers_resolve_scene_recalls_to_the_scene_lights() -> None:
    """members: which bridge rules can move a light. A scene recall moves the
    scene's own lights, whatever group it names (iConnectHue's `Sensor N.restore` recalls on group 0)."""
    import tests.e2e.test_effects_stream as t
    groups = {"83": {"lights": ["10"]}, "85": {"lights": ["16", "27"]}}
    scenes = {"s1": {"lights": ["10"]}}
    rules = {"29": {"actions": [{"address": "/groups/83/action", "body": {"scene": "s1"}}]},
             "14": {"actions": [{"address": "/groups/0/action", "body": {"scene": "s1"}}]},
             "15": {"actions": [{"address": "/groups/85/action", "body": {"on": False}}]},
             "40": {"actions": [{"address": "/lights/17/state", "body": {"on": True}}]},
             "41": {"actions": [{"address": "/sensors/51/state", "body": {"status": 0}}]}}
    m = t.rule_movers(rules, groups, scenes)
    assert m == {"29": {"10"}, "14": {"10"}, "15": {"16", "27"}, "40": {"17"}, "41": set()}


def test_a2_nonmember_change_is_commanded_state_only() -> None:
    """The bridge re-derives ct in xy mode and `reachable` is not commanded state: neither is a change."""
    import tests.e2e.test_effects_stream as t
    off = {"on": False, "bri": 2, "colormode": "xy", "xy": [0.6482, 0.2873], "ct": 500, "reachable": True}
    assert t.nonmember_change(off, {**off, "ct": 153}) is None
    assert t.nonmember_change(off, {**off, "reachable": False}) is None
    ch = t.nonmember_change(off, {**off, "on": True, "bri": 254, "reachable": False})
    assert ch is not None and ch["fields"] == ["bri", "on", "reachable"]
    assert ch["before"]["reachable"] is True and ch["after"]["reachable"] is False and ch["after"]["bri"] == 254


def test_a2_nonmember_change_attributed_only_to_a_rule_that_fired_and_moves_it() -> None:
    import tests.e2e.test_effects_stream as t
    movers = {"11": {"16", "27"}, "17": {"17"}, "99": {"16"}}
    before = {"11": 59, "17": 12, "99": 4}
    after = {"11": 60, "17": 12, "99": 4}
    assert t.attributed_rules("16", movers, before, after) == ["11"]
    assert t.attributed_rules("17", movers, before, after) == []  # rule 17 moves it but did not fire
    assert t.attributed_rules("10", movers, before, after) == []  # rule 11 fired but does not move 10


def test_a2_nonmembers_one_rule_moving_two_lights_explains_both() -> None:
    """One rule firing moves two non-members in the same sample: both changes are the rule's, neither unexplained;
    a change with no rule fired is unexplained."""
    from types import SimpleNamespace
    import tests.e2e.test_effects_stream as t
    lights = {"16": {"on": False, "bri": 2, "colormode": "xy", "xy": [0.6, 0.3], "ct": 500},
              "27": {"on": False, "bri": 2, "colormode": "xy", "xy": [0.6, 0.3], "ct": 500},
              "17": {"on": False, "bri": 128, "colormode": "xy", "xy": [0.4, 0.4], "ct": 350}}
    rules = {"11": {"timestriggered": 5, "actions": [{"address": "/groups/85/action", "body": {"on": True}}]}}
    reader = SimpleNamespace(get_class=lambda c: {"rules": rules, "groups": {"85": {"lights": ["16", "27"]}},
                                                  "scenes": {}}[c])
    nm = t.NonMembers(SimpleNamespace(reader=reader, light=lambda lid: dict(lights[lid])), ["16", "27", "17"])  # type: ignore[arg-type]
    rules["11"]["timestriggered"] = 6
    lights["16"]["on"] = lights["27"]["on"] = True
    nm.sample()
    assert [(c["light"], c["source"]) for c in nm.changes] == [("16", "bridge_rule"), ("27", "bridge_rule")]
    lights["17"]["bri"] = 254
    nm.sample()
    assert nm.changes[-1]["light"] == "17" and nm.changes[-1]["source"] == "unexplained" and nm.unexplained == 1


@pytest.mark.parametrize(("created", "active_s", "gate", "ok"), [
    (False, 2.9, "start-warm", True), (False, 3.01, "start-warm", False),
    (True, 3.8, "start-cold", True), (True, 5.01, "start-cold", False),
    (None, 3.8, "start-warm", False),  # unknown is never the looser cold limit
    (True, float("inf"), "start-cold", False)])
def test_a1_cold_and_warm_limits(created: bool | None, active_s: float, gate: str, ok: bool) -> None:
    """Start: warm <= 3.0 s, cold (the start created the configuration) <= 5.0 s; both hard."""
    import tests.e2e.test_effects_stream as t
    timings = {} if created is None else {"config_created": created}
    v = t.a1_verdict(timings, active_s, active_streamer_is_web=True)
    assert (v["gate"], v["pass"]) == (gate, ok)
    assert v["limit_s"] == (5.0 if gate == "start-cold" else 3.0)
    assert t.a1_verdict(timings, 1.0, active_streamer_is_web=False)["pass"] is False


@pytest.mark.parametrize(("per_light", "puts", "after", "left", "e9", "ok"), [
    ({"8": "restored", "23": "unknown_owner", "24": "restored"}, {"23": []}, True, [], [], True),
    ({"8": "restored", "23": "restored", "24": "restored"}, {}, True, [], [], True),
    ({"8": "restored", "23": "neither", "24": "restored"}, {}, True, [], [], False),  # e.g. a written `failed`
    ({"8": "restored", "23": "unknown_owner", "24": "restored"}, {"23": [{"addr": "/lights/23/state"}]}, True, [],
     [], False),  # a PUT reached a light that matched nothing
    ({"8": "restored", "23": "unknown_owner", "24": "restored"}, {"23": []}, False, [], [], False),
    ({"8": "restored", "23": "unknown_owner", "24": "restored"}, {"23": []}, True, [{"light": "23"}], [], False),
    ({"8": "restored", "23": "restored", "24": "restored"}, {}, True, [], ["open op x"], False)])
def test_a5_cleanup_verdict_fails_closed(per_light: dict[str, str], puts: dict[str, list[object]], after: bool,
                                         left: list[object], e9: list[str], ok: bool) -> None:
    """Restored-or-unknown_owner per light, zero PUTs to an unmatched light, every
    pre-image back after Restore, no obligation left, the leftovers check holds."""
    import tests.e2e.test_effects_stream as t
    assert t.a5_cleanup_verdict(per_light, puts, {k: after for k in per_light}, left, e9) is ok



@pytest.mark.parametrize(("stages", "total", "ok"), [
    # a live stop-restore palette rep: bridge stop-PUT ack 3.275 s, engine stages 1.307 s, overall 5.573 s => pass
    ({"stop_put_ack": 3.275, "inactive_observed": 3.656, "readback_match.8": 4.928, "readback_match.23": 4.945,
      "readback_match.24": 4.963}, 5.573, True),
    ({"inactive_observed": 1.0, "readback_match.8": 3.1, "readback_match.23": 1.2, "readback_match.24": 1.3}, 3.5,
     False),  # one light's readback 2.1 s after inactive
    ({"inactive_observed": 1.0, "readback_match.8": 2.0}, 7.01, False),  # past the 7.0 s ceiling
    ({"readback_match.8": 2.0}, 3.0, False),  # no inactive stage: never a pass on missing stages
    (None, 3.0, False)])
def test_a4_engine_stage_gate(stages: dict[str, float] | None, total: float, ok: bool) -> None:
    """Engine-owned stages <= 2.0 s, overall <= 7.0 s hard ceiling."""
    import tests.e2e.test_effects_stream as t
    assert t.a4_verdict(stages, total, restored=True, close_reason="stopped", still_active=False)["pass"] is ok
    if ok:
        assert t.a4_verdict(stages, total, restored=False, close_reason="stopped", still_active=False)["pass"] is False
        assert t.a4_verdict(stages, total, restored=True, close_reason="failed", still_active=False)["pass"] is False
        assert t.a4_verdict(stages, total, restored=True, close_reason="stopped", still_active=True)["pass"] is False


@pytest.mark.parametrize(("close_reason", "owed", "ok"), [
    ("restore_failed", ["8"], True),  # a live dtls-drop case: projection restore_failed + obligation 8
    ("failed", ["8"], False),  # the projection must say restore_failed when an obligation is open
    ("failed", [], True),  # exhausted, every light restored: build-1 failed
    ("restore_failed", [], False), (None, [], False)])
def test_a5c_close_judged_on_the_projection(close_reason: str | None, owed: list[str], ok: bool) -> None:
    """dtls-drop(c) asserts the projection's `restore_failed` + obligation present, not `failed`."""
    import tests.e2e.test_effects_stream as t
    assert t.a5c_close_ok(close_reason, owed) is ok


_ORACLE_3A = {"8": {"on": True, "bri": 150, "colormode": "xy", "xy": [0.3, 0.35], "ct": 153},
              "23": {"on": True, "bri": 120, "colormode": "ct", "ct": 330},
              "24": {"on": False, "bri": 128, "colormode": "xy", "xy": [0.448, 0.4047], "ct": 350}}
_SCENE_READ_ON_24 = {"on": False, "bri": 254, "colormode": "xy", "xy": [0.4479, 0.4047], "ct": 350}


def test_watch_ignores_harness_lines_from_before_its_span() -> None:
    """A live sigterm running rep: the fixture's pre-image PUT on 24 landed ~1.5 s before the watch
    started; Mid Closet motion then recalled scene "Read" on 24 with no Hue Bridge UI line. That earlier line must not
    explain the house change: the run is discarded (source_other), never judged."""
    import threading
    import time
    from types import SimpleNamespace

    from tests.e2e.test_effects_stream import Watch

    state = {k: dict(v) for k, v in _ORACLE_3A.items()}
    lock = threading.Lock()
    pre_put = SimpleNamespace(ts=time.time() - 1.5, addr="/lights/24/state")

    def light(lid: str) -> dict:
        with lock:
            return dict(state[lid])
    w = Watch(SimpleNamespace(light=light, px=SimpleNamespace(lines=[pre_put])), _ORACLE_3A)  # type: ignore[arg-type]
    try:
        with lock:
            state["24"] = dict(_SCENE_READ_ON_24)
        assert _wait_for(lambda: bool(w.foreign))
        assert [f["light"] for f in w.foreign] == ["24"]
    finally:
        w.stop()


def test_watch_sees_a_change_between_the_oracle_read_and_its_first_sample() -> None:
    """the house change can land between the oracle read and the watch's first sample; the watch starts
    from the oracle, so that change is still foreign."""
    from types import SimpleNamespace

    from tests.e2e.test_effects_stream import Watch

    live = {**_ORACLE_3A, "24": dict(_SCENE_READ_ON_24)}
    w = Watch(SimpleNamespace(light=lambda lid: dict(live[lid]), px=SimpleNamespace(lines=[])),  # type: ignore[arg-type]
              _ORACLE_3A)
    try:
        assert _wait_for(lambda: bool(w.foreign))
        assert [f["light"] for f in w.foreign] == ["24"]
    finally:
        w.stop()


def test_stream_module_resolves_inherited_debt_before_first_rep(tmp_path, monkeypatch) -> None:
    from types import SimpleNamespace
    import tests.e2e.test_effects_stream as t
    calls = []
    probe = SimpleNamespace(ledger=SimpleNamespace(touch=lambda *a: None), light=lambda lid: {},
                            configs=lambda: [], evidence=tmp_path / "v02a-p0")
    monkeypatch.setattr(t, "_prime_proxy", lambda *a: None)
    monkeypatch.setattr(t, "Product", lambda *a: SimpleNamespace(do=lambda *a, **kw: {}, close=lambda: None))
    monkeypatch.setattr(t, "resolve_leftovers", lambda *a: calls.append("resolve") or {"ok": True})
    fixture = t.fx_mod.__wrapped__(probe)
    try:
        next(fixture)
        assert calls == ["resolve"]
    finally:
        fixture.close()


def test_reap_products_ends_every_live_product() -> None:
    """a refused start raised out of the sigterm body and left its product holding the journal; the teardown ends
    every product still alive, and one already gone is left alone."""
    from types import SimpleNamespace

    import tests.e2e.test_effects_stream as t
    closed: list[int] = []

    def prod(pid: int, alive: bool) -> object:
        return SimpleNamespace(pid=pid, proc=SimpleNamespace(poll=lambda: None if alive else 0),
                               close=lambda: closed.append(pid))
    ps = [prod(1, True), prod(2, False), prod(3, True)]
    assert sorted(t.reap_products(ps)) == [1, 3] and closed == [3, 1] and ps == []  # type: ignore[arg-type]
