"""A bridge that got a new address (a router handed it a new DHCP lease).

1. At start, a bridge that cannot be reached is shown unreachable and retried; the app starts and serves the others
   (before: `ReadOnlyBridgeClient.__init__` raised from `start_live` and the process exited).
2. Pairing (the Pair page and `setup`) at an address that answers with an already-paired bridge id updates that
   bridge's stored address and keeps its key: no link button, no new key, the journal untouched.

Both settings files are covered (one settings file per install): Compose (hue_bridge_ui.env, sourced into the
environment) and the add-on (settings.json under HUE_BRIDGE_UI_HOME). Every bridge is `tests.fakebridge` on 127.0.0.1.
"""

from __future__ import annotations

import json
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hue_bridge_ui import setup
from hue_bridge_ui.config import load
from hue_bridge_ui.pairing import PairingJob
from hue_bridge_ui.runtime import Runtime, build_app
from hue_bridge_ui.web.app import CSRF_HEADER
from hue_bridge_ui.web.ingress import SUPERVISOR
from tests.fakebridge import PKI, FakeBridge, TLSServer, _handler, make_pki, serve, synthetic_key

BID = "001788FFFE00C0DE"  # invented
BID2 = "001788FFFE00BEEF"
PREFIX = "/api/hassio_ingress/AbCdEf0123456789xyz"
HOST = "ha.test:8123"
INGRESS = {"X-Ingress-Path": PREFIX, "X-Remote-User-Id": "u1", "Host": HOST}
ORIGIN = {"Origin": f"http://{HOST}"}
JOB = "pair"


def _dump(bid: str, room: str) -> dict[str, Any]:
    return {"config": {"name": f"Bridge {bid[-4:]}", "bridgeid": bid, "apiversion": "1.78.0", "swversion": "1978418030",
                       "modelid": "BSB002", "mac": "00:17:88:00:c0:de", "whitelist": {}},
            "lights": {}, "sensors": {}, "rules": {}, "scenes": {}, "schedules": {}, "resourcelinks": {},
            "groups": {"1": {"name": room, "type": "Room", "class": "Office", "lights": [],
                             "state": {"all_on": False, "any_on": False}, "action": {"on": False}}}}


@pytest.fixture(scope="module")
def pkis(tmp_path_factory: pytest.TempPathFactory) -> tuple[PKI, PKI, Path]:
    """One PKI per bridge id, and one CA bundle trusting both (what HUE_BRIDGE_UI_CA names)."""
    d = tmp_path_factory.mktemp("pki")
    p1, p2 = make_pki(d / "a", BID), make_pki(d / "b", BID2)
    bundle = d / "bundle.pem"
    bundle.write_text(p1.ca.read_text() + p2.ca.read_text())
    return p1, p2, bundle


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = int(s.getsockname()[1])
    s.close()  # nothing listens here now: a dead address
    return port


@contextmanager
def serve_on(fb: FakeBridge, pki: PKI, port: int) -> Iterator[int]:
    """`tests.fakebridge.serve` on a chosen port: the dead address coming back."""
    srv = TLSServer.__new__(TLSServer)
    ThreadingHTTPServer.__init__(srv, ("127.0.0.1", port), _handler(fb))
    import ssl
    srv._ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    srv._ctx.load_cert_chain(str(pki.leaf_cert), str(pki.leaf_key))
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield port
    finally:
        srv.shutdown()
        srv.server_close()


def _keys(data: Path) -> tuple[str, str]:
    k1, k2 = synthetic_key(), synthetic_key()
    (data / "keys").mkdir(parents=True, exist_ok=True)
    (data / "keys" / f"{BID}.key").write_text(k1 + "\n")
    (data / "keys" / f"{BID2}.key").write_text(k2 + "\n")
    return k1, k2


def _base(data: Path, bundle: Path) -> dict[str, str]:
    return {"HUE_BRIDGE_UI_DB": str(data / "state.db"), "HUE_BRIDGE_UI_JOURNAL_DIR": str(data / "journal"),
            "HUE_BRIDGE_UI_SSE": "0", "HUE_BRIDGE_UI_CA": str(bundle)}


def _settings(data: Path, kind: str, bridges: str, monkeypatch: pytest.MonkeyPatch,
              bundle: Path, **extra: str) -> dict[str, str]:
    """The process environment `serve` starts with. Compose: the env file's values are in the environment.
    Add-on: they are in settings.json, which `load` folds in from HUE_BRIDGE_UI_HOME."""
    filed = {"HUE_BRIDGE_UI_BRIDGES": bridges,
             f"HUE_BRIDGE_UI_KEYFILE_{BID}": str(data / "keys" / f"{BID}.key"),
             f"HUE_BRIDGE_UI_KEYFILE_{BID2}": str(data / "keys" / f"{BID2}.key"), **extra}
    env = _base(data, bundle)
    if kind == "addon":
        monkeypatch.setenv("HUE_BRIDGE_UI_HOME", str(data))
        (data / "settings.json").write_text(json.dumps(filed))
        return {**env, "HUE_BRIDGE_UI_INGRESS": "1", "HUE_BRIDGE_UI_HOME": str(data)}
    monkeypatch.delenv("HUE_BRIDGE_UI_HOME", raising=False)
    return {**env, **filed}


# ---------------------------------------------------------------- 1. a dead address at start
@pytest.mark.parametrize("kind", ["compose", "addon"])
def test_a_bridge_dead_at_start_is_unreachable_and_the_others_serve(kind: str, tmp_path: Path, pkis: Any,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    p1, p2, bundle = pkis
    data = tmp_path.resolve()
    k1, k2 = _keys(data)
    dead = _free_port()
    live = FakeBridge(dump=_dump(BID2, "Live Room"), key=k2)
    with serve(live, p2.leaf_cert, p2.leaf_key) as port:
        env = _settings(data, kind, f"{BID}@127.0.0.1:{dead},{BID2}@127.0.0.1:{port}", monkeypatch, bundle,
                        HUE_BRIDGE_UI_WRITABLE_BRIDGES="none")
        with Runtime(load(env)) as rt:
            rt.start_live(threads=False)  # before: BridgeError (ConnectError) out of ReadOnlyBridgeClient.__init__
            rt.open_writers()
            h = rt.health()
            assert h["bridges"][BID]["reachable"] is False and h["bridges"][BID]["poll_failures"] == 1
            assert "v1 GET" in h["bridges"][BID]["last_error"]
            assert h["bridges"][BID2]["reachable"] is True
            assert [a["kind"] for a in h["recent_alerts"] if a["bridge_id"] == BID] == ["bridge_unreachable"]
            assert rt.pollers[BID].pending and not rt.pollers[BID2].pending
            headers = INGRESS if kind == "addon" else {}
            if kind == "addon":
                app = build_app(rt)
                c = TestClient(app, base_url=f"http://{HOST}", client=(SUPERVISOR, 50000))
                r = c.get("/", headers=headers)
                assert r.status_code == 200 and "Live Room" in r.text
            # still dead: the retry records another failed poll, nothing raises
            assert rt.pollers[BID].retry_startup() is False
            assert rt.health()["bridges"][BID]["poll_failures"] == 2
            # it comes back: the retry starts it and the cache holds its house
            back = FakeBridge(dump=_dump(BID, "Back Room"), key=k1)
            with serve_on(back, p1, dead):
                assert rt.pollers[BID].retry_startup() is True
                assert not rt.pollers[BID].pending
                b = rt.health()["bridges"][BID]
                assert b["reachable"] is True and b["poll_failures"] == 0 and b["last_error"] == ""
                assert rt.cache.get(BID, "groups", "1")["name"] == "Back Room"
            assert rt.restart_requested is False  # read-only: no writer waited for it


def test_a_writable_bridge_dead_at_start_opens_no_writer_and_restarts_when_it_answers(
        tmp_path: Path, pkis: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A writer opens with crash recovery against the live bridge, so a dead one gets none at start; when the bridge
    answers the app restarts (as a pairing does) and opens it like the others."""
    p1, p2, bundle = pkis
    data = tmp_path.resolve()
    k1, k2 = _keys(data)
    dead = _free_port()
    live = FakeBridge(dump=_dump(BID2, "Live Room"), key=k2)
    with serve(live, p2.leaf_cert, p2.leaf_key) as port:
        env = _settings(data, "addon", f"{BID}@127.0.0.1:{dead},{BID2}@127.0.0.1:{port}", monkeypatch, bundle,
                        HUE_BRIDGE_UI_WRITABLE_BRIDGES=BID)
        with Runtime(load(env)) as rt:
            rt.start_live(threads=False)
            rt.open_writers()
            assert rt.writers == {} and rt.writers_deferred == {BID}
            with serve_on(FakeBridge(dump=_dump(BID, "Back Room"), key=k1), p1, dead):
                assert rt.pollers[BID].retry_startup() is True
            assert rt.restart_requested is True


def test_the_poll_thread_retries_a_dead_bridge_until_it_answers(tmp_path: Path, pkis: Any,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    p1, _p2, bundle = pkis
    data = tmp_path.resolve()
    k1, _k2 = _keys(data)
    dead = _free_port()
    env = _settings(data, "compose", f"{BID}@127.0.0.1:{dead}", monkeypatch, bundle,
                    HUE_BRIDGE_UI_WRITABLE_BRIDGES="none", HUE_BRIDGE_UI_POLL_S="0.2")
    with Runtime(load(env)) as rt:
        assert rt.settings.poll_s == 0.2
        rt.start_live()  # threads: the poller retries every interval
        assert rt.pollers[BID].pending
        with serve_on(FakeBridge(dump=_dump(BID, "Back Room"), key=k1), p1, dead):
            end = time.monotonic() + 10
            while rt.pollers[BID].pending and time.monotonic() < end:
                time.sleep(0.05)
            assert not rt.pollers[BID].pending
            assert rt.health()["bridges"][BID]["reachable"] is True
            p = rt.pollers[BID]
            p.stop()  # before the bridge and the cache go away (close() does not join the poll thread)
            assert p._thread is not None
            p._thread.join(5)


def test_a_bridge_answering_during_start_up_starts_its_event_stream_once(tmp_path: Path, pkis: Any,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """A poll thread that starts the pending bridge at once must not add to `rt.sse` while
    start_live starts the initial streams (RuntimeError at start-up) or start one start_live also starts."""
    import hue_bridge_ui.runtime as runtime
    from hue_bridge_ui.bridge.poll import Poller

    p1, p2, bundle = pkis
    data = tmp_path.resolve()
    k1, k2 = _keys(data)
    dead = _free_port()
    starts: list[tuple[str, bool]] = []
    rt_box: list[Runtime] = []

    class FakeSSE:
        def __init__(self, client: Any, *_a: Any, **_k: Any) -> None:
            self.bridge_id = client.bridge_id

        def start(self) -> None:  # records whether a recovery callback could already run
            starts.append((self.bridge_id, rt_box[0].pollers[BID].on_up is not None))

        def stop(self) -> None:
            pass

    def instant_recovery(self: Poller) -> None:  # the poll thread's first retry answers at once
        if self.pending:
            with serve_on(FakeBridge(dump=_dump(BID, "Back Room"), key=k1), p1, dead):
                assert self.retry_startup() is True

    monkeypatch.setattr(runtime, "SSEConsumer", FakeSSE)
    monkeypatch.setattr(Poller, "start", instant_recovery)
    live = FakeBridge(dump=_dump(BID2, "Live Room"), key=k2)
    with serve(live, p2.leaf_cert, p2.leaf_key) as port:
        env = _settings(data, "compose", f"{BID}@127.0.0.1:{dead},{BID2}@127.0.0.1:{port}", monkeypatch, bundle,
                        HUE_BRIDGE_UI_WRITABLE_BRIDGES="none", HUE_BRIDGE_UI_SSE="1")
        with Runtime(load(env)) as rt:
            rt_box.append(rt)
            rt.start_live()  # before: BID's stream started twice (by `_bridge_up` and by start_live's loop)
            assert not rt.pollers[BID].pending
            assert sorted(starts) == sorted([(BID, True), (BID2, False)])  # BID2 before any callback could run; each once
            assert set(rt.sse) == {BID, BID2}


def test_a_writable_bridge_answering_before_open_writers_still_restarts(tmp_path: Path, pkis: Any,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """The deferral is decided in start_live, before any poll thread runs, so a recovery between
    start_live and open_writers still asks for the restart that opens its writer."""
    p1, p2, bundle = pkis
    data = tmp_path.resolve()
    k1, k2 = _keys(data)
    dead = _free_port()
    live = FakeBridge(dump=_dump(BID2, "Live Room"), key=k2)
    with serve(live, p2.leaf_cert, p2.leaf_key) as port:
        env = _settings(data, "addon", f"{BID}@127.0.0.1:{dead},{BID2}@127.0.0.1:{port}", monkeypatch, bundle,
                        HUE_BRIDGE_UI_WRITABLE_BRIDGES=BID)
        with Runtime(load(env)) as rt:
            rt.start_live(threads=False)
            assert rt.writers_deferred == {BID}
            with serve_on(FakeBridge(dump=_dump(BID, "Back Room"), key=k1), p1, dead):
                assert rt.pollers[BID].retry_startup() is True  # answers before open_writers ran
            assert rt.restart_requested is True  # before: no restart, and writes stayed off
            rt.open_writers()
            assert rt.writers == {}


def test_a_late_api_version_refusal_is_recorded_and_persisted(tmp_path: Path, pkis: Any,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    """A bridge unreachable at start that comes back with an incompatible API version is refused
    as at start: `Runtime.refused`, health, and the stored metadata (not the earlier connection error)."""
    import sqlite3

    p1, _p2, bundle = pkis
    data = tmp_path.resolve()
    k1, _k2 = _keys(data)
    dead = _free_port()
    env = _settings(data, "compose", f"{BID}@127.0.0.1:{dead}", monkeypatch, bundle,
                    HUE_BRIDGE_UI_WRITABLE_BRIDGES="none", HUE_BRIDGE_UI_POLL_S="0.2")
    old = _dump(BID, "Old Room")
    old["config"]["apiversion"] = "1.77.0"  # below the default floor (>=1.78.0)
    with Runtime(load(env)) as rt:
        rt.start_live()  # threads: the poller retries every interval
        assert rt.pollers[BID].pending
        with serve_on(FakeBridge(dump=old, key=k1), p1, dead):
            end = time.monotonic() + 10
            while BID not in rt.refused and time.monotonic() < end:
                time.sleep(0.05)
            p = rt.pollers[BID]
            assert p._thread is not None
            p._thread.join(5)  # the loop ends on a refusal
            assert not p._thread.is_alive()
        assert rt.refused == {BID: "apiversion"}  # before: {} (in-memory meta only)
        b = rt.health()["bridges"][BID]
        assert b["refused"] == "apiversion" and b["reachable"] is False and b["last_error"] == "refused(apiversion)"
        assert "refused_apiversion" in [a["kind"] for a in rt.health()["recent_alerts"] if a["bridge_id"] == BID]
    with sqlite3.connect(data / "state.db") as db:
        (meta,), = db.execute("SELECT meta FROM bridges WHERE bridge_id=?", (BID,))
    assert json.loads(meta)["last_error"] == "refused(apiversion)"  # before: the earlier ConnectError


# ---------------------------------------------------------------- 2. pair at the new address
def _journal(data: Path) -> dict[str, bytes]:
    j = data / "journal" / BID
    j.mkdir(parents=True, exist_ok=True)
    (j / "journal.jsonl").write_text('{"kind":"note"}\n')
    return {str(p): p.read_bytes() for p in sorted((data / "journal").rglob("*")) if p.is_file()}


@pytest.mark.parametrize("kind", ["compose", "addon"])
def test_setup_at_a_new_address_of_a_paired_bridge_moves_it_and_keeps_its_key(kind: str, tmp_path: Path, pkis: Any,
                                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    p1, _p2, _bundle = pkis
    data = tmp_path.resolve()
    if kind == "addon":
        monkeypatch.setenv("HUE_BRIDGE_UI_HOME", str(data))
    else:
        monkeypatch.delenv("HUE_BRIDGE_UI_HOME", raising=False)
    first = FakeBridge(dump=_dump(BID, "Room"), key="not-a-paired-key", link_button=True)
    with serve(first, p1.leaf_cert, p1.leaf_key) as port:
        old = f"127.0.0.1:{port}"
        assert setup.run(data, [old], ca=p1.ca, say=lambda s: None, sleep=lambda s: None) == 0
    (key, _ck), = first.paired.items()
    keyfile = data / "keys" / f"{BID}.key"
    key_bytes = keyfile.read_bytes()
    journal = _journal(data)
    moved = FakeBridge(dump=_dump(BID, "Room"), key=key)  # the same bridge, same key, new address
    out: list[str] = []
    with serve(moved, p1.leaf_cert, p1.leaf_key) as port:
        new = f"127.0.0.1:{port}"
        assert setup.run(data, [new], ca=p1.ca, say=out.append, sleep=lambda s: None) == 0
    assert moved.pair_attempts == 0 and not moved.paired  # no link button, no new key
    assert f"moved {BID} from {old} to {new}; its key is kept" in out
    assert keyfile.read_bytes() == key_bytes
    assert {str(p): p.read_bytes() for p in sorted((data / "journal").rglob("*")) if p.is_file()} == journal
    if kind == "addon":
        filed = json.loads((data / "settings.json").read_text())
        assert not (data / "hue_bridge_ui.env").exists()
    else:
        filed = setup.read_env(data / "hue_bridge_ui.env")
        assert not (data / "settings.json").exists()
    assert filed["HUE_BRIDGE_UI_BRIDGES"] == f"{BID}@{new}"
    assert filed[f"HUE_BRIDGE_UI_KEYFILE_{BID}"] == str(keyfile)


def test_the_pair_page_moves_a_bridge_the_app_could_not_reach_at_start(tmp_path: Path, pkis: Any,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    """The case found live: settings.json names the old address, the add-on starts (the bridge unreachable), and
    the owner types the new address on the Pair page."""
    p1, _p2, bundle = pkis
    data = tmp_path.resolve()
    k1, _k2 = _keys(data)
    (data / "keys" / f"{BID2}.key").unlink()
    dead = _free_port()
    env = _settings(data, "addon", f"{BID}@127.0.0.1:{dead}", monkeypatch, bundle,
                    HUE_BRIDGE_UI_WRITABLE_BRIDGES="none")
    filed = json.loads((data / "settings.json").read_text())
    del filed[f"HUE_BRIDGE_UI_KEYFILE_{BID2}"]
    (data / "settings.json").write_text(json.dumps(filed))
    journal = _journal(data)
    key_bytes = (data / "keys" / f"{BID}.key").read_bytes()
    restarts: list[str] = []
    moved = FakeBridge(dump=_dump(BID, "Moved Room"), key=k1)
    with serve(moved, p1.leaf_cert, p1.leaf_key) as port, Runtime(load(env)) as rt:
        new = f"127.0.0.1:{port}"
        rt.start_live(threads=False)
        rt.open_writers()
        assert rt.health()["bridges"][BID]["reachable"] is False
        rt.pairing = PairingJob(data, ca=bundle, restart=lambda: restarts.append("restart"), boot=rt.started_at,
                                wait_s=3.0, restart_after_s=0.0, allow=lambda ip: True)
        app = build_app(rt)
        c = TestClient(app, base_url=f"http://{HOST}", client=(SUPERVISOR, 50000), follow_redirects=False)
        page = c.get("/pair", headers=INGRESS)
        assert page.status_code == 200 and "got a new address" in page.text
        csrf = {CSRF_HEADER: c.get("/api/csrf", headers=INGRESS).json()["csrf"]}
        url = f"/api/write/{JOB}"  # the app's own write route (TestClient), never a bridge: tests/test_exemptions.py
        r = c.post(url, json={"address": new}, headers={**INGRESS, **ORIGIN, **csrf})
        assert r.status_code == 202, r.text
        end = time.monotonic() + 15
        while (s := c.get("/api/pair", headers=INGRESS).json())["state"] not in ("restarting", "failed"):
            assert time.monotonic() < end, s
            time.sleep(0.05)
        assert s["state"] == "restarting" and s["bridge_id"] == BID and s["moved"] == new, s
        for _ in range(100):
            if restarts:
                break
            time.sleep(0.02)
        assert restarts == ["restart"]
    assert moved.pair_attempts == 0 and not moved.paired
    assert {p for _m, p in moved.calls} == {"/api/0/config", f"/api/{k1}/config"}  # the keyless read + key check
    after = json.loads((data / "settings.json").read_text())
    assert after["HUE_BRIDGE_UI_BRIDGES"] == f"{BID}@{new}"
    assert after[f"HUE_BRIDGE_UI_KEYFILE_{BID}"] == str(data / "keys" / f"{BID}.key")
    assert (data / "keys" / f"{BID}.key").read_bytes() == key_bytes
    assert {str(p): p.read_bytes() for p in sorted((data / "journal").rglob("*")) if p.is_file()} == journal
