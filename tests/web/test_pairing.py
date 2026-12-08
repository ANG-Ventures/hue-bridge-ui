"""Pairing a bridge from the page (add-on mode: HUE_BRIDGE_UI_INGRESS=1 with HUE_BRIDGE_UI_HOME).

Every bridge is `tests.fakebridge` on 127.0.0.1, so the job is built with an `allow` that admits loopback; the
public-address test uses the real check. Requests play the Supervisor (TCP peer 172.30.32.2), as test_addon_mode does.
"""

from __future__ import annotations

import json
import os
import queue
import socket
import stat
import subprocess
import sys
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hue_bridge_ui import pairing as pairing_mod
from hue_bridge_ui import runtime
from hue_bridge_ui.config import load
from hue_bridge_ui.pairing import PairingJob, lan_address
from hue_bridge_ui.runtime import Runtime, build_app
from hue_bridge_ui.web.app import CSRF_HEADER
from hue_bridge_ui.web.ingress import SUPERVISOR
from tests._fixtures import REPO
from tests.fakebridge import PKI, FakeBridge, make_pki, serve

BID = "001788FFFE00C0DE"  # invented
BID2 = "001788FFFE00BEEF"
PREFIX = "/api/hassio_ingress/AbCdEf0123456789xyz"
HOST = "ha.test:8123"
INGRESS = {"X-Ingress-Path": PREFIX, "X-Remote-User-Id": "u1", "Host": HOST}
ORIGIN = {"Origin": f"http://{HOST}"}
PAIR_ROUTES = {"/pair", "/api/pair", "/api/write/pair"}
JOB = "pair"


def _dump(bid: str, room: str) -> dict[str, Any]:
    return {"config": {"name": f"Bridge {bid[-4:]}", "bridgeid": bid, "apiversion": "1.78.0", "swversion": "1978418030",
                       "modelid": "BSB002", "mac": "00:17:88:00:c0:de", "whitelist": {}},
            "lights": {}, "sensors": {}, "rules": {}, "scenes": {}, "schedules": {}, "resourcelinks": {},
            "groups": {"1": {"name": room, "type": "Room", "class": "Office", "lights": [],
                             "state": {"all_on": False, "any_on": False}, "action": {"on": False}}}}


@pytest.fixture(scope="module")
def pki(tmp_path_factory: pytest.TempPathFactory) -> PKI:
    return make_pki(tmp_path_factory.mktemp("pki"), BID)


@contextmanager
def bridge(pki: PKI, bid: str = BID, room: str = "Paired Room", **kw: Any) -> Iterator[tuple[FakeBridge, str]]:
    fb = FakeBridge(dump=_dump(bid, room), key="not-a-paired-key", **kw)
    with serve(fb, pki.leaf_cert, pki.leaf_key) as port:
        yield fb, f"127.0.0.1:{port}"


def _env(data: Path, pki: PKI) -> dict[str, str]:
    return {"HUE_BRIDGE_UI_INGRESS": "1", "HUE_BRIDGE_UI_HOME": str(data), "HUE_BRIDGE_UI_DB": str(data / "state.db"),
            "HUE_BRIDGE_UI_JOURNAL_DIR": str(data / "journal"), "HUE_BRIDGE_UI_SSE": "0",
            "HUE_BRIDGE_UI_CA": str(pki.ca), "HUE_BRIDGE_UI_WRITABLE_BRIDGES": "none"}


@pytest.fixture
def data(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    d = (tmp_path / "data").resolve()
    d.mkdir()
    monkeypatch.setenv("HUE_BRIDGE_UI_HOME", str(d))  # setup.run reads the process environment for the add-on path
    return d


@contextmanager
def app(data: Path, pki: PKI, *, allow: Any = lambda ip: True, wait_s: float = 3.0,
        **extra: str) -> Iterator[tuple[TestClient, Runtime, list[str]]]:
    """The add-on server as `serve` builds it from the data folder (settings.json read afresh), with a pairing job
    whose restart only records itself."""
    restarts: list[str] = []
    with Runtime(load({**_env(data, pki), **extra})) as rt:
        rt.start_live(threads=False)
        rt.open_writers()
        rt.pairing = PairingJob(data, ca=pki.ca, restart=lambda: restarts.append("restart"), boot=rt.started_at,
                                wait_s=wait_s, restart_after_s=0.0, allow=allow)
        application = build_app(rt)
        c = TestClient(application, base_url=f"http://{HOST}", client=(SUPERVISOR, 50000), follow_redirects=False)
        yield c, rt, restarts


def _csrf(c: TestClient) -> dict[str, str]:
    r = c.get("/api/csrf", headers=INGRESS)
    assert r.status_code == 200, r.text
    return {CSRF_HEADER: r.json()["csrf"]}


def _post(c: TestClient, address: str, headers: dict[str, str]) -> Any:
    url = f"/api/write/{JOB}"  # the app's own write route (TestClient), never a bridge: tests/test_exemptions.py
    return c.post(url, json={"address": address}, headers=headers)


def _pair(c: TestClient, address: str, **headers: str) -> Any:
    return _post(c, address, {**INGRESS, **ORIGIN, **_csrf(c), **headers})


def _wait(c: TestClient, *states: str, timeout: float = 15.0) -> dict[str, Any]:
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        s = c.get("/api/pair", headers=INGRESS).json()
        if s["state"] in states:
            return s
        time.sleep(0.05)
    raise AssertionError(f"pairing never reached {states}: {s}")


def _snapshot(d: Path) -> dict[str, bytes]:
    return {str(p.relative_to(d)): p.read_bytes() for p in sorted(d.rglob("*"))
            if p.is_file() and p.parent.name != "journal" and not p.name.startswith("state.db")}


# ---------------------------------------------------------------- first run
def test_first_run_starts_with_no_bridge_and_serves_only_the_pair_page(data: Path, pki: PKI) -> None:
    with app(data, pki) as (c, rt, _):
        assert rt.settings.bridges == ()
        r = c.get("/", headers=INGRESS)
        assert r.status_code == 200
        assert "<h2>Pair a bridge</h2>" in r.text and "Pair this bridge</button>" in r.text
        assert 'name="address"' in r.text and 'class="main"' not in r.text  # no nav: the one page
        assert "Demo house" not in r.text and "demo" not in r.text.lower()
        for path in ("/devices", "/scenes", "/pair", "/capacity"):
            red = c.get(path, headers=INGRESS)
            assert red.status_code == 303 and red.headers["location"] == PREFIX + "/", path
        assert c.get("/api/pair", headers=INGRESS).json()["state"] == "idle"


# ---------------------------------------------------------------- the job
def test_happy_path_writes_settings_and_keys_then_the_app_comes_back_serving_the_bridge(data: Path, pki: PKI) -> None:
    with bridge(pki, press_link_after=1) as (fb, target):
        with app(data, pki) as (c, _rt, restarts):
            r = _pair(c, target)
            assert r.status_code == 202 and r.json()["state"] in ("checking", "waiting"), r.text
            s = _wait(c, "restarting", "failed")
            assert s["state"] == "restarting", s
            assert s["bridge"] == "Bridge C0DE" and s["bridge_id"] == BID
            for _ in range(100):
                if restarts:
                    break
                time.sleep(0.02)
            assert restarts == ["restart"]
        (key, ck), = fb.paired.items()
        sj = data / "settings.json"
        assert json.loads(sj.read_text()) == {
            "HUE_BRIDGE_UI_BRIDGES": f"{BID}@{target}",
            f"HUE_BRIDGE_UI_KEYFILE_{BID}": str(data / "keys" / f"{BID}.key"),
            f"HUE_BRIDGE_UI_CLIENTKEYFILE_{BID}": str(data / "keys" / f"{BID}.clientkey")}
        for f in (sj, data / "keys" / f"{BID}.key", data / "keys" / f"{BID}.clientkey"):
            assert stat.S_IMODE(f.stat().st_mode) == 0o600, f
        assert (data / "keys" / f"{BID}.key").read_text().strip() == key
        assert not (data / "frontdoor.secret").exists() and not (data / "frontdoor.password").exists()
        # the rails: only the requests setup already makes (keyless config read, pairing POST, nothing else)
        assert {m for m, _p in fb.calls} <= {"GET", "POST"}
        assert {p for _m, p in fb.calls} <= {"/api/0/config", "/api"}, fb.calls
        # the restart: a new server reads settings.json afresh and serves the bridge (what the re-exec boots)
        with app(data, pki) as (c2, rt2, _):
            assert [b.bridge_id for b in rt2.settings.bridges] == [BID]
            home = c2.get("/", headers=INGRESS)
            assert home.status_code == 200 and "Paired Room" in home.text and "Pair a bridge" not in home.text
            dev = c2.get("/devices", headers=INGRESS)
            assert dev.status_code == 200 and f'href="{PREFIX}/pair">Pair another bridge</a>' in dev.text
            health = c2.get("/health", headers=INGRESS).json()
            assert health["started_at"] == rt2.started_at and list(health["bridges"]) == [BID]


def test_button_not_pressed_answers_in_the_page_and_writes_nothing(data: Path, pki: PKI) -> None:
    with bridge(pki) as (fb, target), app(data, pki, wait_s=1.0) as (c, _rt, restarts):
        assert _pair(c, target).status_code == 202
        assert _wait(c, "waiting")["left_s"] <= 1
        s = _wait(c, "failed")
        # by the name the countdown used (four-bridge house, 2026-12-06: the id alone did not say which bridge)
        assert s["message"] == f"Bridge {BID[-4:]}: the link button was not pressed within 1 s.", s
        assert restarts == [] and not fb.paired
    assert _snapshot(data) == {}


def test_a_bridge_with_no_name_is_named_by_its_id_when_the_button_is_not_pressed(data: Path, pki: PKI) -> None:
    with bridge(pki) as (fb, target), app(data, pki, wait_s=1.0) as (c, _rt, _r):
        del fb.dump["config"]["name"]
        assert _pair(c, target).status_code == 202
        w = _wait(c, "waiting")
        assert "bridge" not in w and w["bridge_id"] == BID, w  # the countdown says "the bridge", never "?"
        s = _wait(c, "failed")
        assert s["message"] == f"{BID}: the link button was not pressed within 1 s.", s


def test_a_second_job_while_one_runs_is_refused(data: Path, pki: PKI) -> None:
    with bridge(pki) as (_fb, target), app(data, pki, wait_s=2.0) as (c, _rt, _r):
        assert _pair(c, target).status_code == 202
        r = _pair(c, target)
        assert r.status_code == 409 and r.json()["code"] == "BUSY", r.text
        _wait(c, "failed")
        assert _pair(c, target).status_code == 202  # once it ended, a new one starts
        _wait(c, "failed")


@pytest.mark.parametrize("address", ["8.8.8.8", "1.1.1.1:443", "127.0.0.1", "0.0.0.0", "224.0.0.1",
                                     "100." + "64.0.1", "172.30.32.2", "[::1]:443", "[2001:4860::8888]:443"])
def test_an_address_not_on_the_local_network_is_refused_before_any_request(data: Path, pki: PKI, address: str) -> None:
    with app(data, pki, allow=lan_address) as (c, _rt, _r):
        r = _pair(c, address)
        assert r.status_code == 400 and r.json()["reason"] == "not_local", r.text
        assert "not on your local network" in r.json()["detail"]
        assert c.get("/api/pair", headers=INGRESS).json()["state"] == "idle"
    assert _snapshot(data) == {}


@pytest.mark.parametrize("address", ["192.168.0.20:\u00b2", "192.168.0.20:\u2460", "192.168.0.20:99999",
                                     "192.168.0.20:0"])
def test_a_port_that_is_not_1_to_65535_is_refused_in_place(data: Path, pki: PKI, address: str) -> None:
    # "²" and "①" pass str.isdigit() and int() raised: a 500 on the page. 99999 wraps to 34463 in getaddrinfo.
    with app(data, pki, allow=lan_address) as (c, _rt, _r):
        r = _pair(c, address)
        assert r.status_code == 400 and r.json()["code"] == "ADDRESS", r.text
        assert r.json()["detail"] == f"{address}: the port must be a number from 1 to 65535.", r.text
        assert c.get("/api/pair", headers=INGRESS).json()["state"] == "idle"
    assert _snapshot(data) == {}


def test_the_typed_name_is_resolved_once_and_setup_gets_the_ip(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[str] = []

    def gai(host: str, port: int, **kw: Any) -> list[Any]:
        seen.append(host)
        return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.0.20", port))]

    assert pairing_mod.resolve_lan("hue.lan", getaddrinfo=gai) == "192.168.0.20"
    assert pairing_mod.resolve_lan("hue.lan:8443", getaddrinfo=gai) == "192.168.0.20:8443"
    assert seen == ["hue.lan", "hue.lan"]
    with pytest.raises(pairing_mod.AddressError):
        pairing_mod.resolve_lan("evil.example", getaddrinfo=lambda *a, **k: [(0, 0, 0, "", ("93.184.216.34", 443))])
    for ok in ("192.168.0.20", "10.0.0.5", "172.16.0.9", "169.254.1.1", "fd00::1", "fe80::1"):
        assert lan_address(pairing_mod.ipaddress.ip_address(ok)), ok


@pytest.mark.parametrize("address", ["fd00::1", "[fe80::1]:8443", "[fd00::20]:443"])
def test_an_ipv6_bridge_address_is_refused_before_any_request(data: Path, pki: PKI, address: str) -> None:
    # the live house reads a bridge as IP[:PORT] (runtime.start_live): an IPv6 one would pair, then break every start
    with app(data, pki, allow=lan_address) as (c, _rt, _r):
        r = _pair(c, address)
        assert r.status_code == 400 and r.json()["reason"] == "ipv6", r.text
        assert "IPv4" in r.json()["detail"]
        assert c.get("/api/pair", headers=INGRESS).json()["state"] == "idle"
    assert _snapshot(data) == {}


def test_a_dual_stack_name_resolves_to_its_ipv4_address() -> None:
    def gai(host: str, port: int, **kw: Any) -> list[Any]:
        return [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("fd00::20", port, 0, 0)),
                (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.168.0.20", port))]

    assert pairing_mod.resolve_lan("hue.lan", getaddrinfo=gai) == "192.168.0.20"
    assert pairing_mod.resolve_lan("hue.lan:8443", getaddrinfo=gai) == "192.168.0.20:8443"
    mapped = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("::ffff:192.168.0.50", 443, 0, 0))]
    assert pairing_mod.resolve_lan("hue.lan", getaddrinfo=lambda *a, **k: mapped) == "192.168.0.50"


def test_a_failed_second_pairing_leaves_the_first_bridge_exactly_as_it_was(data: Path, pki: PKI) -> None:
    with bridge(pki, link_button=True) as (_fb, t1):
        with app(data, pki) as (c, _rt, _r):
            assert _pair(c, t1).status_code == 202
            assert _wait(c, "restarting", "failed")["state"] == "restarting"
        before = _snapshot(data)
        assert set(before) == {"settings.json", f"keys/{BID}.key", f"keys/{BID}.clientkey"}
        pki2 = make_pki(data.parent / "pki2", BID2)
        fb2 = FakeBridge(dump=_dump(BID2, "Second"), key="x")  # its button is never pressed
        with serve(fb2, pki2.leaf_cert, pki2.leaf_key) as port2:
            with app(data, pki, wait_s=0.5) as (c, rt, restarts):
                assert [b.bridge_id for b in rt.settings.bridges] == [BID]
                rt.pairing.ca = pki2.ca
                assert _pair(c, f"127.0.0.1:{port2}").status_code == 202
                assert _wait(c, "failed")["state"] == "failed" and restarts == []
        assert _snapshot(data) == before  # not one byte of the first bridge's settings or keys changed


def test_a_second_bridge_paired_from_devices_is_added_beside_the_first(data: Path, pki: PKI) -> None:
    with bridge(pki, link_button=True) as (_fb, t1):
        with app(data, pki) as (c, _rt, _r):
            _pair(c, t1)
            _wait(c, "restarting")
        pki2 = make_pki(data.parent / "pki2", BID2)
        fb2 = FakeBridge(dump=_dump(BID2, "Second"), key="x", link_button=True)
        with serve(fb2, pki2.leaf_cert, pki2.leaf_key) as port2:
            with app(data, pki) as (c, rt, restarts):
                page = c.get("/pair", headers=INGRESS)
                assert page.status_code == 200 and "<h2>Pair another bridge</h2>" in page.text
                rt.pairing.ca = pki2.ca
                assert _pair(c, f"127.0.0.1:{port2}").status_code == 202
                assert _wait(c, "restarting", "failed")["state"] == "restarting"
        sj = json.loads((data / "settings.json").read_text())
        assert sorted(sj["HUE_BRIDGE_UI_BRIDGES"].split(",")) == sorted([f"{BID}@{t1}", f"{BID2}@127.0.0.1:{port2}"])
        assert f"HUE_BRIDGE_UI_KEYFILE_{BID}" in sj and f"HUE_BRIDGE_UI_KEYFILE_{BID2}" in sj


# ---------------------------------------------------------------- the write guard
def test_missing_csrf_and_another_sites_origin_are_refused(data: Path, pki: PKI) -> None:
    with app(data, pki) as (c, _rt, _r):
        r = _post(c, "192.168.0.20", {**INGRESS, **ORIGIN})
        assert r.status_code == 403 and r.json()["reason"] == "csrf"
        r = _post(c, "192.168.0.20", {**INGRESS, **_csrf(c), "Origin": "https://evil.example"})
        assert r.status_code == 403 and r.json()["reason"] == "cross_origin"
        r = _post(c, "192.168.0.20", {**INGRESS, **_csrf(c)})
        assert r.status_code == 403 and r.json()["reason"] == "cross_origin"  # no Origin at all
        r = _post(c, "192.168.0.20", {**INGRESS, **ORIGIN, **_csrf(c), "X-Remote-User-Id": ""})
        assert r.status_code == 401
        assert c.get("/api/pair", headers=INGRESS).json()["state"] == "idle"


def test_nothing_is_routed_with_addon_mode_off(tmp_path: Path, pki: PKI, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.web.test_web import _offline_root
    from tests._fixtures import HOUSE_ENV

    monkeypatch.delenv("HUE_BRIDGE_UI_HOME", raising=False)
    (tmp_path / "secret").write_text("s" * 32 + "\n")
    cases = [{"HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret")},  # Compose
             {"HUE_BRIDGE_UI_INGRESS": "1"},  # add-on mode without a data folder
             {"HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"), "HUE_BRIDGE_UI_HOME": str(tmp_path)}]  # no ingress
    for i, extra in enumerate(cases):
        d = tmp_path / f"c{i}"
        d.mkdir()
        s = load({**HOUSE_ENV, "HUE_BRIDGE_UI_DB": str(d / "state.db"), **extra},
                 offline=_offline_root(d, poison=False))
        with Runtime(s) as rt:
            rt.start_offline(s.offline)  # type: ignore[arg-type]
            assert rt.pairing_job() is None
            paths = {getattr(r, "path", "") for r in build_app(rt).routes}
            assert not paths & PAIR_ROUTES, (extra, paths & PAIR_ROUTES)
            assert "/api/csrf" not in paths  # offline, no writer: still no write route at all
    with pytest.raises(Exception, match="HUE_BRIDGE_UI_BRIDGES not set"):  # Compose with no bridge still refuses
        load({"HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret")})


# ---------------------------------------------------------------- restart: re-exec
def _pump(p: subprocess.Popen[str]) -> queue.Queue[str | None]:
    """The child's output lines on a queue, read by a thread (None at EOF): a blocking readline() in the test would
    never see its deadline if the child stalls without printing or exiting."""
    q: queue.Queue[str | None] = queue.Queue()

    def read() -> None:
        assert p.stdout is not None
        for line in p.stdout:
            q.put_nowait(line.rstrip())
        q.put_nowait(None)

    threading.Thread(target=read, name="child-output", daemon=True).start()
    return q


def _read_until(q: queue.Queue[str | None], lines: list[str], done: Callable[[], bool], *, timeout: float) -> None:
    """Append lines until `done()` or EOF; not done within `timeout` (even with the child silent) fails with its log."""
    end = time.monotonic() + timeout
    while not done():
        try:
            line = q.get(timeout=max(0.0, end - time.monotonic()))
        except queue.Empty:
            pytest.fail(f"child stalled: not done within {timeout:.0f} s; its log:\n" + "\n".join(lines))
        if line is None:
            return
        lines.append(line)


def test_a_stalled_child_fails_the_read_with_its_log_instead_of_hanging() -> None:
    p = subprocess.Popen([sys.executable, "-c", "import time; print('booting', flush=True); time.sleep(600)"],
                         stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    lines: list[str] = []
    try:
        t0 = time.monotonic()
        with pytest.raises(pytest.fail.Exception, match="(?s)child stalled.*booting"):
            _read_until(_pump(p), lines, lambda: False, timeout=1.0)
        assert time.monotonic() - t0 < 10 and lines == ["booting"]
    finally:
        p.kill()
        p.wait(timeout=30)


def test_main_re_execs_the_same_serve_with_the_environment_from_before_settings_json(
        data: Path, pki: PKI, monkeypatch: pytest.MonkeyPatch) -> None:
    (data / "settings.json").write_text(json.dumps({"HUE_BRIDGE_UI_OWNER": "ace"}))
    for k, v in _env(data, pki).items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("HUE_BRIDGE_UI_OWNER", raising=False)
    monkeypatch.setenv("HUE_BRIDGE_UI_LISTEN", f"unix:{data / 'ui.sock'}")
    before = dict(os.environ)
    calls: list[tuple[str, list[str], dict[str, str]]] = []
    monkeypatch.setattr(runtime, "serve", lambda rt: rt.request_restart())
    monkeypatch.setattr(runtime.os, "execve", lambda exe, argv, env: calls.append((exe, argv, env)))
    try:
        assert runtime.main(["serve"]) == 0
    finally:
        os.environ.pop("HUE_BRIDGE_UI_OWNER", None)  # load() folded settings.json into this process
    (exe, argv, env), = calls
    assert exe == sys.executable and argv == [sys.executable, "-m", "hue_bridge_ui", "serve"]
    assert env == before and "HUE_BRIDGE_UI_OWNER" not in env  # the new process reads settings.json itself


def test_the_paired_process_re_execs_in_place_into_the_live_house(tmp_path: Path, pki: PKI) -> None:
    """The real thing, in a child process: first run (no bridge), the page's job pairs the fake bridge, the server
    stops and re-execs `python -m hue_bridge_ui serve`; the SAME pid then serves the paired bridge."""
    data = (tmp_path / "data").resolve()
    data.mkdir()
    sock = data / "ui.sock"
    env = {**{k: v for k, v in os.environ.items() if not k.startswith("HUE_BRIDGE_UI_")}, **_env(data, pki),
           "HUE_BRIDGE_UI_LISTEN": f"unix:{sock}", "PYTHONPATH": str(REPO)}
    boot = ("import sys, time, hue_bridge_ui.runtime as r\n"
            "def serve(rt):\n"
            "    job = rt.pairing_job(); job.allow = lambda ip: True; job.restart_after_s = 0.0\n"
            "    print('first-run bridges', len(rt.settings.bridges), flush=True)\n"
            "    code, out = job.start(sys.argv[1]); print('start', code, flush=True)\n"
            "    while not rt.restart_requested: time.sleep(0.05)\n"
            "r.serve = serve\n"
            "sys.exit(r.main(['serve']))\n")
    with bridge(pki, press_link_after=1) as (fb, target):
        p = subprocess.Popen([sys.executable, "-c", boot, target], env=env, cwd=str(tmp_path),
                             stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        lines: list[str] = []
        q = _pump(p)
        try:
            def relistening() -> bool:  # the re-exec'd server is listening: a "listening on" after the restart line
                r = next((i for i, x in enumerate(lines) if "restarting into the live house" in x), None)
                return r is not None and any("listening on" in x for x in lines[r:])

            _read_until(q, lines, relistening, timeout=60)
            log = "\n".join(lines)
            assert "first-run bridges 0" in log and "start 202" in log, log
            assert "bridge paired: restarting into the live house" in log, log
            assert p.poll() is None, log  # still running: replaced in place, not exited
            cmdline = Path(f"/proc/{p.pid}/cmdline")
            if cmdline.exists():
                assert cmdline.read_bytes().split(b"\0")[1:4] == [b"-m", b"hue_bridge_ui", b"serve"]
            for _ in range(100):  # the re-exec'd server polls the paired bridge with the new key
                if any(m == "GET" and p_.startswith("/api/") and p_.count("/") >= 3 and "/api/0/" not in p_
                       for m, p_ in fb.calls):
                    break
                time.sleep(0.1)
            (key, _ck), = fb.paired.items()
            assert any(path.startswith(f"/api/{key}") for _m, path in fb.calls), fb.calls[-5:]
            # it answers on its socket (the supervisor door refuses a peer that is not the Supervisor: 403)
            for _ in range(100):
                try:
                    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as cs:
                        cs.settimeout(5)
                        cs.connect(str(sock))
                        cs.sendall(b"GET /health HTTP/1.1\r\nHost: x\r\nConnection: close\r\n\r\n")
                        head = cs.recv(64)
                    break
                except OSError:
                    time.sleep(0.1)
            assert head.startswith(b"HTTP/1.1 403"), head
            print(f"re-exec: pid {p.pid} first run -> paired {BID} -> same pid serving; "
                  f"{len(fb.calls)} bridge requests")
        finally:
            p.terminate()
            try:
                p.wait(timeout=30)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait(timeout=30)
            rest: list[str] = []
            _read_until(q, rest, lambda: False, timeout=30)  # to EOF: the child is gone, its pipe closes
            out = "\n".join(rest)
        # a graceful stop, as on main: uvicorn shuts down, then re-raises the SIGTERM it caught (rc -15)
        assert p.returncode in (0, -15) and "Finished server process" in out, "\n".join(lines) + out
