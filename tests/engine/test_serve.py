"""The engine's start refusals (`hue_bridge_ui.engine.serve.checks`) and the host-side CLI."""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest

from hue_bridge_ui.engine import cli
from hue_bridge_ui.engine.core import StartRefused
from hue_bridge_ui.engine.serve import RUNBOOK, checks, run

OK = {"HUE_BRIDGE_UI_ENGINE": "on", "HUE_BRIDGE_UI_ENGINE_BROKER": "10.0.0.9:1883", "HUE_BRIDGE_UI_BRIDGES": "EC5EEDFFFEAF55DC@192.0.2.201"}


def test_checks_pass() -> None:
    assert checks(OK, clock_unsynced=lambda: False) == (True, "10.0.0.9", 1883, "127.0.0.1:8443")
    assert checks({**OK, "HUE_BRIDGE_UI_ENGINE": "off"}, clock_unsynced=lambda: False)[0] is False


@pytest.mark.parametrize("env,anchor", [
    ({**OK, "HUE_BRIDGE_UI_ENGINE": "yes"}, "must be 'on' or 'off'"),
    ({**OK, "HUE_BRIDGE_UI_ENGINE_BROKER": "nohost"}, "#broker-config"),
    ({**OK, "HUE_BRIDGE_UI_ENGINE_BROKER": "192.0.2.201:1883"}, "#broker-is-a-hue-bridge"),
    ({**OK, "HUE_BRIDGE_UI_ENGINE_LISTEN": "0.0.0.0:8443"}, "#bind"),
    ({**OK, "HUE_BRIDGE_UI_ENGINE_LISTEN": "[::]:8443"}, "#bind"),
])
def test_checks_refuse(env: dict[str, str], anchor: str) -> None:
    with pytest.raises(StartRefused, match=re.escape(anchor)):
        checks(env, clock_unsynced=lambda: False)


def test_unsynced_clock_refuses() -> None:
    with pytest.raises(StartRefused, match="#clock-unsynchronised"):
        checks(OK, clock_unsynced=lambda: True)


def test_run_refuses_with_exit_2(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    assert run(tmp_path, {**OK, "HUE_BRIDGE_UI_ENGINE_BROKER": "192.0.2.201:1883"}) == 2
    assert "refusing to start" in caplog.text and RUNBOOK in caplog.text


def test_init_mints_a_locally_administered_id_and_pki(tmp_path: Path) -> None:
    bid = cli.init(tmp_path / "s", "engine.lan")
    assert re.fullmatch(r"02[0-9A-F]{14}", bid) and not bid.startswith("ECB5FA")
    assert cli.init(tmp_path / "s", "engine.lan") == bid  # idempotent
    pki = tmp_path / "s" / "pki"
    assert oct(pki.stat().st_mode & 0o777) == "0o700"
    assert oct((pki / "leaf.key").stat().st_mode & 0o777) == "0o600"
    out = subprocess.run(["openssl", "x509", "-in", str(pki / "leaf.pem"), "-noout", "-subject"], capture_output=True,
                         text=True, check=True).stdout
    assert bid.lower() in out  # the leaf CN = the bridge id, as Hue Bridge UI's TLS pin expects
    subprocess.run(["openssl", "verify", "-CAfile", str(pki / "ca.pem"), str(pki / "leaf.pem")], check=True,
                   capture_output=True)


def test_cli_requests_reach_the_engine(tmp_path: Path) -> None:
    from tests.engine.conftest import make_rig
    sd = tmp_path / "e"
    r = make_rig(sd)
    try:
        assert cli.main(["linkbutton", "--state", str(sd), "--seconds", "5"]) == 0
        assert list((sd / "requests").glob("*.json"))
        r.settle(0.2)
        assert not list((sd / "requests").glob("*.json"))  # consumed on the next tick
        from hue_bridge_ui.engine import api
        out = api.handle(r.e, "POST", "/api", {"devicetype": "x#y"})[1]
        assert "success" in out[0]
        r.settle(6)
        assert api.handle(r.e, "POST", "/api", {"devicetype": "x#z"})[1][0]["error"]["type"] == 101
    finally:
        r.e.store.close()


def test_cli_fires_lists_records(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    d = tmp_path / "fires"
    d.mkdir()
    (d / "fires.jsonl").write_text(json.dumps({"seq": 1, "kind": "intent"}) + "\n" + json.dumps({"seq": 2}) + "\n")
    assert cli.main(["fires", "--state", str(tmp_path), "--since", "1"]) == 0
    assert capsys.readouterr().out.strip() == json.dumps({"seq": 2})
