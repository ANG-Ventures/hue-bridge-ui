"""`hue_bridge_ui setup`: pairing by link button against the fake bridge, the files it
writes, idempotency, a refused certificate, and mDNS discovery against a loopback responder. No request leaves
the machine: every bridge is `tests.fakebridge` on 127.0.0.1 and mDNS is answered by a local socket."""

from __future__ import annotations

import json
import os
import socket
import stat
import subprocess
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hue_bridge_ui import setup
from hue_bridge_ui.config import Settings, load
from hue_bridge_ui.runtime import Runtime, build_app
from hue_bridge_ui.runtime import main as hue_bridge_ui_main
from hue_bridge_ui.web.app import PRINCIPAL_HEADER, SECRET_HEADER
from tests._fixtures import FIXTURES
from tests.fakebridge import PKI, FakeBridge, make_pki, serve

BID = "001788FFFE00C0DE"  # invented
BID2 = "001788FFFE00BEEF"


def _dump(bid: str, name: str = "Test Bridge") -> dict[str, Any]:
    return {"config": {"name": name, "bridgeid": bid, "apiversion": "1.78.0", "swversion": "1978418030",
                       "modelid": "BSB002", "mac": "00:17:88:00:c0:de", "whitelist": {}},
            "lights": {}, "groups": {}}


@pytest.fixture(autouse=True)
def _compose(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every test starts as a Compose install (HUE_BRIDGE_UI_HOME unset); the add-on tests set it themselves."""
    monkeypatch.delenv("HUE_BRIDGE_UI_HOME", raising=False)


@pytest.fixture(scope="module")
def pki(tmp_path_factory: pytest.TempPathFactory) -> PKI:
    return make_pki(tmp_path_factory.mktemp("pki"), BID)


@contextmanager
def bridge(pki: PKI, **kw: Any) -> Iterator[tuple[FakeBridge, str]]:
    fb = FakeBridge(dump=_dump(BID), key="not-a-paired-key", **kw)
    with serve(fb, pki.leaf_cert, pki.leaf_key) as port:
        yield fb, f"127.0.0.1:{port}"


def _run(data: Path, target: str, pki: PKI, out: list[str], **kw: Any) -> int:
    kw.setdefault("wait_s", 5.0)
    return setup.run(data, [target], ca=pki.ca, say=out.append, sleep=lambda s: None, **kw)


def _snapshot(d: Path) -> dict[str, tuple[int, bytes]]:
    return {str(p.relative_to(d)): (p.stat().st_mtime_ns, p.read_bytes()) for p in sorted(d.rglob("*")) if p.is_file()}


def test_first_run_pairs_and_writes_0600_then_a_second_run_writes_nothing(pki: PKI, tmp_path: Path) -> None:
    data = tmp_path / "data"
    out: list[str] = []
    with bridge(pki, press_link_after=2) as (fb, target):
        assert _run(data, target, pki, out) == 0
        assert fb.pair_attempts == 3  # two refused (button not pressed), the third paired
        (key, ck), = fb.paired.items()
        assert fb.dump["config"]["whitelist"][key] == {"name": "hue_bridge_ui#web"}
        files = {p.name for p in data.rglob("*") if p.is_file()}
        assert files == {f"{BID}.key", f"{BID}.clientkey", "frontdoor.secret", "frontdoor.password", "hue_bridge_ui.env"}
        for p in data.rglob("*"):
            if p.is_file():
                assert stat.S_IMODE(p.stat().st_mode) == 0o600, p
        assert (data / "keys" / f"{BID}.key").read_text().strip() == key
        assert (data / "keys" / f"{BID}.clientkey").read_text().strip() == ck
        assert len((data / "frontdoor.secret").read_text().strip()) == 64
        env = setup.read_env(data / "hue_bridge_ui.env")
        assert env == {"HUE_BRIDGE_UI_BRIDGES": f"{BID}@{target}",
                       "HUE_BRIDGE_UI_SECRET_FILE": str(data.resolve() / "frontdoor.secret"),
                       f"HUE_BRIDGE_UI_CLIENTKEYFILE_{BID}": str(data.resolve() / "keys" / f"{BID}.clientkey"),
                       f"HUE_BRIDGE_UI_KEYFILE_{BID}": str(data.resolve() / "keys" / f"{BID}.key")}
        text = "\n".join(out)
        secret = (data / "frontdoor.secret").read_text().strip()
        for value in (key, ck, secret):
            assert value not in text  # a key, client key or secret is never printed
        assert "press the round link button" in text and "done: 5 file(s) written" in text

        before = _snapshot(data)
        out2: list[str] = []
        assert _run(data, target, pki, out2) == 0
        assert fb.pair_attempts == 3 and len(fb.paired) == 1  # no new pairing
        assert _snapshot(data) == before  # not one byte (or mtime) rewritten
        assert any(line.startswith("exists ") and line.endswith(".key (the bridge still accepts it)")
                   for line in out2)
        assert out2[-1] == "done: everything exists, nothing written"
        assert not any("password" in line and "shown once" in line for line in out2)


def test_link_button_never_pressed_refuses_and_writes_no_key(pki: PKI, tmp_path: Path) -> None:
    out: list[str] = []
    with bridge(pki) as (fb, target):
        assert _run(tmp_path, target, pki, out, wait_s=0.0) == 1
        assert fb.pair_attempts == 1 and not fb.paired
    assert not (tmp_path / "keys").exists() and not (tmp_path / "hue_bridge_ui.env").exists()
    assert "link button was not pressed" in out[-1]


def test_a_key_the_bridge_no_longer_accepts_is_replaced(pki: PKI, tmp_path: Path) -> None:
    setup.write_secret(tmp_path / "keys" / f"{BID}.key", "revoked-or-from-another-bridge\n")
    with bridge(pki, link_button=True) as (fb, target):
        assert _run(tmp_path, target, pki, []) == 0
        (key, _ck), = fb.paired.items()
    assert (tmp_path / "keys" / f"{BID}.key").read_text().strip() == key


def test_a_bridge_without_a_pinned_certificate_is_refused_before_pairing(pki: PKI, tmp_path: Path) -> None:
    """The keyless config is read unpinned; pairing is pinned, so a certificate from another root never gets a POST."""
    fb = FakeBridge(dump=_dump(BID), key="x", link_button=True)
    out: list[str] = []
    with serve(fb, pki.other_ca_cert, pki.other_ca_key) as port:
        assert _run(tmp_path, f"127.0.0.1:{port}", pki, out) == 1
    assert fb.pair_attempts == 0 and not fb.paired
    assert "not a Hue bridge certificate" in out[-1]
    assert not (tmp_path / "keys").exists()


def test_a_second_bridge_is_added_to_the_same_env(pki: PKI, tmp_path: Path) -> None:
    pki2 = make_pki(tmp_path / "pki2", BID2)
    with bridge(pki, link_button=True) as (_fb, t1):
        assert _run(tmp_path / "d", t1, pki, []) == 0
    fb2 = FakeBridge(dump=_dump(BID2, "Second"), key="x", link_button=True)
    with serve(fb2, pki2.leaf_cert, pki2.leaf_key) as port:
        assert setup.run(tmp_path / "d", [f"127.0.0.1:{port}"], ca=pki2.ca, say=lambda s: None) == 0
    env = setup.read_env(tmp_path / "d" / "hue_bridge_ui.env")
    assert env["HUE_BRIDGE_UI_BRIDGES"] == f"{BID}@{t1},{BID2}@127.0.0.1:{port}"
    assert {f"HUE_BRIDGE_UI_KEYFILE_{BID}", f"HUE_BRIDGE_UI_KEYFILE_{BID2}"} <= set(env)


def test_a_later_bridge_failing_still_names_the_earlier_paired_key_in_the_env(pki: PKI, tmp_path: Path) -> None:
    """Bridge 1 pairs, bridge 2 does not answer: the refusal stands (rc 1), and hue_bridge_ui.env names bridge 1's key,
    which a re-run with no address then finishes."""
    with socket.socket() as closed:
        closed.bind(("127.0.0.1", 0))
        dead = f"127.0.0.1:{closed.getsockname()[1]}"  # bound, never listening: connection refused
        out: list[str] = []
        with bridge(pki, link_button=True) as (fb, target):
            rc = setup.run(tmp_path, [target, dead], ca=pki.ca, say=out.append, sleep=lambda s: None, wait_s=1.0)
            assert rc == 1 and len(fb.paired) == 1
            assert any(line.startswith("refused: 127.0.0.1: no Hue bridge answered") for line in out), out
            env = setup.read_env(tmp_path / "hue_bridge_ui.env")
            assert env == {"HUE_BRIDGE_UI_BRIDGES": f"{BID}@{target}",
                           f"HUE_BRIDGE_UI_CLIENTKEYFILE_{BID}": str(tmp_path.resolve() / "keys" / f"{BID}.clientkey"),
                           f"HUE_BRIDGE_UI_KEYFILE_{BID}": str(tmp_path.resolve() / "keys" / f"{BID}.key")}
            assert out[-1] == f"kept {BID}; run setup again with the address of the bridge that failed"
            assert setup.run(tmp_path, [], ca=pki.ca, say=lambda s: None, discover=list) == 0
            assert len(fb.paired) == 1  # the key the first run wrote is the one in use
    env = setup.read_env(tmp_path / "hue_bridge_ui.env")
    assert env["HUE_BRIDGE_UI_BRIDGES"] == f"{BID}@{target}" and "HUE_BRIDGE_UI_SECRET_FILE" in env


def test_env_file_sourced_by_sh_gives_the_same_values(pki: PKI, tmp_path: Path) -> None:
    """compose.example.yaml's entrypoint does `set -a; . /data/hue_bridge_ui.env`: sh must read what read_env reads."""
    with bridge(pki, link_button=True) as (_fb, target):
        assert _run(tmp_path, target, pki, []) == 0
    envfile = tmp_path / "hue_bridge_ui.env"
    got = subprocess.run(["sh", "-c", 'set -a; . "$1"; env', "sh", str(envfile)], capture_output=True, text=True,
                         env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")}, check=True).stdout
    shell = dict(line.split("=", 1) for line in got.splitlines() if line.startswith("HUE_BRIDGE_UI_"))
    assert shell == setup.read_env(envfile)


def test_no_address_and_no_mdns_answer_refuses_with_the_way_out(tmp_path: Path) -> None:
    out: list[str] = []
    assert setup.run(tmp_path, [], say=out.append, discover=list) == 1
    assert "hue_bridge_ui setup 192.168.0.50" in out[-1]
    assert not any(tmp_path.iterdir())


def test_mdns_find_reports_hosts_that_answer_for_hue_tcp() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv.bind(("127.0.0.1", 0))
    seen: list[bytes] = []

    def answer() -> None:
        data, peer = srv.recvfrom(9000)
        seen.append(data)
        srv.sendto(b"\x00\x00\x84\x00" + b"\x00" * 8 + b"\x0cother-device\x04_hue\x04_tcp\x05local\x00", peer)

    t = threading.Thread(target=answer, daemon=True)
    t.start()
    try:
        assert setup.mdns_find(timeout=1.0, addr=srv.getsockname()) == ["127.0.0.1"]
    finally:
        t.join(2)
        srv.close()
    assert seen and b"\x04_hue\x04_tcp\x05local\x00\x00\x0c\x80\x01" in seen[0]  # PTR question, QU bit


def test_mdns_find_ignores_answers_for_other_services() -> None:
    srv = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    srv.bind(("127.0.0.1", 0))

    def answer() -> None:
        _data, peer = srv.recvfrom(9000)
        srv.sendto(b"\x00\x00\x84\x00" + b"\x00" * 8 + b"\x08_airplay\x04_tcp\x05local\x00", peer)

    t = threading.Thread(target=answer, daemon=True)
    t.start()
    try:
        assert setup.mdns_find(timeout=0.5, addr=srv.getsockname()) == []
    finally:
        t.join(2)
        srv.close()


@pytest.mark.parametrize("address", ["192.168.0.20:\u00b2", "192.168.0.20:\u2460", "192.168.0.20:99999",
                                     "192.168.0.20:0", "192.168.0.20:65536"])
def test_setup_refuses_a_port_that_is_not_1_to_65535(tmp_path: Path, address: str,
                                                      capsys: pytest.CaptureFixture[str]) -> None:
    # "²" and "①" pass str.isdigit() and int() raises; getaddrinfo wraps 99999 to 34463 on Linux
    rc = hue_bridge_ui_main(["setup", address, "--data", str(tmp_path), "--wait", "1"])
    out = capsys.readouterr().out
    assert rc == 1 and f"refused: {address}: the port must be a number from 1 to 65535" in out, out
    assert not any(tmp_path.iterdir())


def test_parse_target_keeps_a_valid_port_and_the_default() -> None:
    assert setup.parse_target("192.168.0.20:1") == ("192.168.0.20", 1)
    assert setup.parse_target("192.168.0.20:65535") == ("192.168.0.20", 65535)
    assert setup.parse_target("[fd00::20]:8443") == ("fd00::20", 8443)
    assert setup.parse_target("192.168.0.20") == ("192.168.0.20", 443)
    assert setup.parse_target("fe80::1") == ("fe80::1", 443)


def test_hue_bridge_ui_setup_subcommand_runs_setup(pki: PKI, tmp_path: Path) -> None:
    with bridge(pki, link_button=True) as (fb, target):
        rc = hue_bridge_ui_main(["setup", target, "--data", str(tmp_path), "--wait", "1", "--ca", str(pki.ca)])
        assert rc == 0 and len(fb.paired) == 1
    assert (tmp_path / "hue_bridge_ui.env").exists()


def test_offline_demo_writes_secret_password_and_env_without_a_bridge(tmp_path: Path) -> None:
    out: list[str] = []
    assert setup.run(tmp_path, [], say=out.append, discover=list, offline=Path("/app/fixtures/house-a")) == 0
    env = setup.read_env(tmp_path / "hue_bridge_ui.env")
    assert env == {"HUE_BRIDGE_UI_OFFLINE": "/app/fixtures/house-a", "HUE_BRIDGE_UI_DB": str(tmp_path.resolve() / "demo.db"),
                   "HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path.resolve() / "frontdoor.secret")}
    assert not (tmp_path / "keys").exists()


def test_pairing_after_the_demo_leaves_demo_mode(pki: PKI, tmp_path: Path) -> None:
    assert setup.run(tmp_path, [], say=lambda s: None, offline=Path("/fx")) == 0
    with bridge(pki, link_button=True) as (_fb, target):
        assert _run(tmp_path, target, pki, []) == 0
    env = setup.read_env(tmp_path / "hue_bridge_ui.env")
    assert "HUE_BRIDGE_UI_OFFLINE" not in env and env["HUE_BRIDGE_UI_BRIDGES"] == f"{BID}@{target}"
    assert "HUE_BRIDGE_UI_DB" not in env  # the live house does not reload the demo's cached bridges


def _home(data: Path, ca: Path, monkeypatch: pytest.MonkeyPatch) -> str:
    """Home as `serve` would render it from DIR/hue_bridge_ui.env (the image's default database under DIR)."""
    monkeypatch.setattr(Settings, "db_path", data / "state.db")  # stands in for the image's /data/state.db
    env = {**setup.read_env(data / "hue_bridge_ui.env"), "HUE_BRIDGE_UI_CA": str(ca), "HUE_BRIDGE_UI_SSE": "0"}
    with Runtime(load(env)) as rt:
        if rt.settings.offline is not None:
            rt.start_offline(rt.settings.offline)
        else:
            rt.start_live(threads=False)
        secret = (data / "frontdoor.secret").read_text().strip()
        with TestClient(build_app(rt), base_url="http://localhost") as c:
            r = c.get("/", headers={PRINCIPAL_HEADER: "owner", SECRET_HEADER: secret})
        assert r.status_code == 200, r.text[:300]
        return r.text


def test_after_the_demo_a_real_setup_shows_only_the_paired_bridge(pki: PKI, tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """Once a bridge is paired, Home shows that bridge's rooms and none of the demo house's."""
    data = tmp_path / "data"
    assert setup.run(data, [], say=lambda s: None, offline=FIXTURES) == 0
    demo_room = "Laundry Room"
    assert demo_room in _home(data, pki.ca, monkeypatch)  # the demo really did show the fixture house
    dump = _dump(BID)
    dump["groups"] = {"1": {"name": "Paired Room", "type": "Room", "class": "Office", "lights": [],
                            "state": {"all_on": False, "any_on": False}, "action": {"on": False}}}
    fb = FakeBridge(dump=dump, key="x", link_button=True)
    with serve(fb, pki.leaf_cert, pki.leaf_key) as port:
        assert _run(data, f"127.0.0.1:{port}", pki, []) == 0
        page = _home(data, pki.ca, monkeypatch)
    assert "Paired Room" in page and demo_room not in page


def test_a_rerun_keeps_a_database_path_the_user_set(pki: PKI, tmp_path: Path) -> None:
    """Only the demo's own HUE_BRIDGE_UI_DB is dropped on a live run."""
    with bridge(pki, link_button=True) as (_fb, target):
        assert _run(tmp_path, target, pki, []) == 0
        env = setup.read_env(tmp_path / "hue_bridge_ui.env")
        env["HUE_BRIDGE_UI_DB"] = "/data/house.db"
        (tmp_path / "hue_bridge_ui.env").write_text("".join(f"{k}={v}\n" for k, v in env.items()))
        assert _run(tmp_path, target, pki, []) == 0
    assert setup.read_env(tmp_path / "hue_bridge_ui.env")["HUE_BRIDGE_UI_DB"] == "/data/house.db"


def test_a_rerun_with_no_address_checks_the_bridges_already_set_up(pki: PKI, tmp_path: Path) -> None:
    with bridge(pki, link_button=True) as (fb, target):
        assert _run(tmp_path, target, pki, []) == 0
        (tmp_path / "frontdoor.password").unlink()  # the documented password reset
        out: list[str] = []
        assert setup.run(tmp_path, [], ca=pki.ca, say=out.append, discover=list) == 0
        assert len(fb.paired) == 1
    assert any("exists" in line and ".key" in line for line in out)
    assert any(line.startswith("front-door sign-in: user owner") for line in out)


# ---------------------------------------------------------------- one settings file per install
def test_compose_writes_only_the_env_file_byte_for_byte_as_before(pki: PKI, tmp_path: Path) -> None:
    """HUE_BRIDGE_UI_HOME unset: no settings.json, and hue_bridge_ui.env has exactly the bytes setup always wrote.
    A settings.json already in the folder is not read and not touched."""
    data = tmp_path.resolve()
    stray = data / "settings.json"
    stray.write_text(json.dumps({"HUE_BRIDGE_UI_DB": "/data/other.db", "HUE_BRIDGE_UI_OWNER": "ace"}))
    before = stray.read_bytes()
    with bridge(pki, link_button=True) as (_fb, target):
        assert _run(data, target, pki, []) == 0
    assert stray.read_bytes() == before
    stray.unlink()
    assert {p.name for p in data.iterdir() if p.is_file()} == {"hue_bridge_ui.env", "frontdoor.secret",
                                                               "frontdoor.password"}
    k = data / "keys"
    assert (data / "hue_bridge_ui.env").read_text() == (
        "# written by `hue_bridge_ui setup`; sourced by compose.example.yaml's entrypoint. No secrets in here.\n"
        f"HUE_BRIDGE_UI_BRIDGES={BID}@{target}\n"
        f"HUE_BRIDGE_UI_SECRET_FILE={data / 'frontdoor.secret'}\n"
        f"HUE_BRIDGE_UI_CLIENTKEYFILE_{BID}={k / (BID + '.clientkey')}\n"
        f"HUE_BRIDGE_UI_KEYFILE_{BID}={k / (BID + '.key')}\n")


def _addon(data: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("HUE_BRIDGE_UI_HOME", str(data))
    return data / "settings.json"


def test_addon_writes_only_settings_json_and_serve_reads_it(pki: PKI, tmp_path: Path,
                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path.resolve()
    sj = _addon(data, monkeypatch)
    out: list[str] = []
    with bridge(pki, link_button=True) as (_fb, target):
        assert _run(data, target, pki, out) == 0
    assert not (data / "hue_bridge_ui.env").exists()
    assert json.loads(sj.read_text()) == {
        "HUE_BRIDGE_UI_BRIDGES": f"{BID}@{target}",
        f"HUE_BRIDGE_UI_CLIENTKEYFILE_{BID}": str(data / "keys" / f"{BID}.clientkey"),
        f"HUE_BRIDGE_UI_KEYFILE_{BID}": str(data / "keys" / f"{BID}.key")}
    # Home Assistant is the add-on's door: no front-door secret and no password (nothing reads them there)
    assert {p.name for p in data.rglob("*") if p.is_file()} == {"settings.json", f"{BID}.key", f"{BID}.clientkey"}
    assert not any("password" in line or "secret" in line for line in out)
    assert stat.S_IMODE(sj.stat().st_mode) == 0o600 and out[-1] == "done: 3 file(s) written"
    assert [b.bridge_id for b in load({"HUE_BRIDGE_UI_HOME": str(data)}).bridges] == [BID]


def test_addon_drops_a_front_door_secret_left_in_settings_json(pki: PKI, tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path.resolve()
    sj = _addon(data, monkeypatch)
    sj.write_text(json.dumps({"HUE_BRIDGE_UI_SECRET_FILE": str(data / "frontdoor.secret")}))
    with bridge(pki, link_button=True) as (_fb, target):
        assert _run(data, target, pki, []) == 0
    assert "HUE_BRIDGE_UI_SECRET_FILE" not in json.loads(sj.read_text())
    assert not (data / "frontdoor.secret").exists() and not (data / "frontdoor.password").exists()


def test_addon_offline_demo_writes_only_settings_json(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path.resolve()
    sj = _addon(data, monkeypatch)
    assert setup.run(data, [], say=lambda s: None, discover=list, offline=Path("/fx")) == 0
    assert not (data / "hue_bridge_ui.env").exists()
    assert json.loads(sj.read_text())["HUE_BRIDGE_UI_OFFLINE"] == "/fx"


def test_addon_rerun_keeps_a_bridge_address_edited_in_settings_json(pki: PKI, tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """The bridge moved (DHCP) and the user fixed its address in settings.json; a re-run checks
    the bridge at the new address and keeps it, and pairs nothing new."""
    data = tmp_path.resolve()
    sj = _addon(data, monkeypatch)
    with bridge(pki, link_button=True) as (fb, target):
        assert _run(data, target, pki, []) == 0
        (key, _ck), = fb.paired.items()
    moved = FakeBridge(dump=_dump(BID), key=key)
    with serve(moved, pki.leaf_cert, pki.leaf_key) as port:
        new = f"127.0.0.1:{port}"
        sj.write_text(json.dumps(json.loads(sj.read_text()) | {"HUE_BRIDGE_UI_BRIDGES": f"{BID}@{new}"}))
        assert setup.run(data, [], ca=pki.ca, say=lambda s: None, discover=list) == 0
        assert not moved.paired
    assert json.loads(sj.read_text())["HUE_BRIDGE_UI_BRIDGES"] == f"{BID}@{new}"
    assert not (data / "hue_bridge_ui.env").exists()


def test_addon_rerun_keeps_a_db_path_and_fences_edited_in_settings_json(pki: PKI, tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    """A DB path, owner and fences set by hand in settings.json survive a re-run that does not
    touch them (setup never decides owner or the fences)."""
    data = tmp_path.resolve()
    sj = _addon(data, monkeypatch)
    mine = {"HUE_BRIDGE_UI_DB": str(data / "house.db"), "HUE_BRIDGE_UI_OWNER": "ace",
            "HUE_BRIDGE_UI_WRITABLE_BRIDGES": "none", "HUE_BRIDGE_UI_EFFECTS_BRIDGES": "none"}
    with bridge(pki, link_button=True) as (_fb, target):
        assert _run(data, target, pki, []) == 0
        sj.write_text(json.dumps(json.loads(sj.read_text()) | mine))
        assert _run(data, target, pki, []) == 0
    after = json.loads(sj.read_text())
    assert {k: after.get(k) for k in mine} == mine and after["HUE_BRIDGE_UI_BRIDGES"] == f"{BID}@{target}"
    assert not (data / "hue_bridge_ui.env").exists()


def test_addon_ignores_an_env_file_in_the_data_folder(pki: PKI, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A hue_bridge_ui.env left in the folder is neither read nor rewritten on the add-on."""
    data = tmp_path.resolve()
    envfile = data / "hue_bridge_ui.env"
    envfile.write_text("HUE_BRIDGE_UI_DB=/data/old.db\nHUE_BRIDGE_UI_BRIDGES=001788FFFE00BEEF@192.0.2.9\n")
    before = envfile.read_bytes()
    sj = _addon(data, monkeypatch)
    with bridge(pki, link_button=True) as (_fb, target):
        assert _run(data, target, pki, []) == 0
    assert envfile.read_bytes() == before
    after = json.loads(sj.read_text())
    assert after["HUE_BRIDGE_UI_BRIDGES"] == f"{BID}@{target}" and "HUE_BRIDGE_UI_DB" not in after


def test_addon_home_naming_another_folder_than_data_refuses(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    data, other = tmp_path / "data", tmp_path / "other"
    monkeypatch.setenv("HUE_BRIDGE_UI_HOME", str(other))
    out: list[str] = []
    assert setup.run(data, [], say=out.append, discover=list, offline=Path("/fx")) == 2
    assert out == [(f"refused: HUE_BRIDGE_UI_HOME is {other} but the data directory is {data.resolve()}; "
                    "they must be the same folder")]
    assert not data.exists() and not other.exists()


def test_addon_malformed_settings_json_refuses_setup_and_is_left_alone(tmp_path: Path,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    data = tmp_path.resolve()
    sj = _addon(data, monkeypatch)
    sj.write_text('{"HUE_BRIDGE_UI_WRITABLE_BRIDGES": 1}')
    before = _snapshot(data)
    out: list[str] = []
    assert setup.run(data, [], say=out.append, discover=list, offline=Path("/fx")) == 2
    assert len(out) == 1 and out[0].startswith("refused: ") and "HUE_BRIDGE_UI_WRITABLE_BRIDGES" in out[0]
    assert _snapshot(data) == before


def test_upgrade_a_folder_from_todays_setup_is_unchanged_by_a_rerun(pki: PKI, tmp_path: Path) -> None:
    """A Compose folder written by today's setup: a re-run (HOME unset) rewrites nothing and creates no settings.json;
    the sourced env file loads the same settings as before."""
    data = tmp_path / "data"
    with bridge(pki, link_button=True) as (_fb, target):
        assert _run(data, target, pki, []) == 0
        old = _snapshot(data)
        before = load(setup.read_env(data / "hue_bridge_ui.env"))
        out: list[str] = []
        assert _run(data, target, pki, out) == 0
    assert _snapshot(data) == old and out[-1] == "done: everything exists, nothing written"
    after = load(setup.read_env(data / "hue_bridge_ui.env"))
    assert (after.bridges, after.db_path, after.secret_file) == (before.bridges, before.db_path, before.secret_file)
