from __future__ import annotations

import json
import subprocess
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

import pytest

from scripts import inventory
from tests._fixtures import FIXTURES, IPS, REPO, load_v1

# Golden numbers, keyed by IP for readability here only.
GOLDEN = {
    "192.0.2.193": {"zombies": 26, "orphans": 0, "disabled": 57, "rules": 194},
    "192.0.2.122": {"zombies": 19, "orphans": 9, "disabled": 82, "rules": 237},
    "192.0.2.93": {"zombies": 0, "orphans": 6, "disabled": 91, "rules": 237},
    "192.0.2.201": {"zombies": 6, "orphans": 0, "disabled": 24, "rules": 128},
}


@pytest.fixture(scope="module")
def gt() -> Mapping[str, Any]:
    return inventory.from_fixtures(FIXTURES)


def test_fixture_run_reproduces_golden(gt: Mapping[str, Any]) -> None:
    by_ip = {b["ip"]: b for b in gt["bridges"].values()}
    got = {ip: {"zombies": b["zombies"], "orphans": b["orphan_virtual_sensors"]["count"],
                "disabled": b["disabled"], "rules": b["counts"]["rules"]} for ip, b in by_ip.items()}
    assert got == GOLDEN


def test_keyed_by_bridge_id(gt: Mapping[str, Any]) -> None:
    ids = {load_v1(ip)["config"]["bridgeid"] for ip in IPS}
    assert set(gt["bridges"]) == ids
    assert all(b["bridge_id"] == k for k, b in gt["bridges"].items())


def test_ref_totals(gt: Mapping[str, Any]) -> None:
    tot = {k: sum(b["refs"][k] for b in gt["bridges"].values()) for k in
           ("rule_condition", "rule_action", "schedule_target", "resourcelink_link")}
    assert tot == {"rule_condition": 2517, "rule_action": 1274, "schedule_target": 94, "resourcelink_link": 955}


def test_owner_histogram_is_tokenised(gt: Mapping[str, Any]) -> None:
    for b in gt["bridges"].values():
        for o in b["owners"]:
            assert o["owner"] == "(none)" or o["owner"].startswith("key:")
        assert sum(o["rules"] for o in b["owners"]) == b["counts"]["rules"]


def test_render_check(tmp_path: Path) -> None:
    j, m = tmp_path / "gt.json", tmp_path / "gt.md"
    assert inventory.main(["--fixtures", str(FIXTURES), "--json", str(j), "--md", str(m)]) == 0
    tool = [sys.executable, str(REPO / "scripts" / "inventory.py"), "render", "--check", "--json", str(j),
            "--md", str(m)]
    ok = subprocess.run(tool, capture_output=True, text=True)
    assert ok.returncode == 0 and ok.stdout.strip() == "table matches json"
    m.write_text(m.read_text() + "edited\n")
    stale = subprocess.run(tool, capture_output=True, text=True)
    assert stale.returncode == 1


# ---- --live dry run against a fake server: GET only, keys never leak ------------------------

# Synthetic 40-char canaries, built at runtime so no key-shaped literal sits in the tree.
RAW_KEY = "canaryOURS" + "x1" * 15
FOREIGN_RAW = "canaryFRGN" + "Z9" * 15


class FakeBridgeHTTP:
    """Wraps the HTTP layer: records every request; serves a fixture with raw keys substituted in."""

    def __init__(self, ip: str) -> None:
        dump = json.loads(json.dumps(load_v1(ip)))
        wl = dump["config"]["whitelist"]
        wl[RAW_KEY] = {"name": "hue_bridge_ui#web"}
        # put a raw foreign key where the bridge really carries one: the dominant rule owner
        owner = max({r["owner"] for r in dump["rules"].values()},
                    key=lambda o: sum(r["owner"] == o for r in dump["rules"].values()))
        assert owner in wl
        text = json.dumps(dump).replace(owner, FOREIGN_RAW)
        self.full = text
        self.bridgeid = dump["config"]["bridgeid"]
        self.calls: list[tuple[str, str]] = []

    def __call__(self, url: str, method: str = "GET") -> bytes:
        self.calls.append((method, url))
        if url.endswith("/api/0/config"):
            return json.dumps({"bridgeid": self.bridgeid, "apiversion": "1.78.0"}).encode()
        if url.endswith(f"/api/{RAW_KEY}"):
            return self.full.encode()
        if url.endswith(f"/api/{RAW_KEY}/capabilities"):
            return json.dumps({"rules": {"available": 13, "conditions": {"available": 900}},
                               "notes": f"/api/{FOREIGN_RAW}/x"}).encode()
        raise AssertionError(f"unexpected url {url}")


def test_live_dry_run_is_get_only_and_tokenised(monkeypatch: pytest.MonkeyPatch,
                                                capsys: pytest.CaptureFixture[str]) -> None:
    fake = FakeBridgeHTTP("192.0.2.122")
    # Wrap the real transport layer: any urlopen with a non-GET Request is recorded and fails.
    import urllib.request

    seen: list[str] = []

    def fake_urlopen(req: urllib.request.Request, timeout: float = 0, context: object = None) -> Any:
        seen.append(req.get_method())
        body = fake(req.full_url, req.get_method())

        class R:
            def __enter__(self) -> "R":
                return self

            def __exit__(self, *a: object) -> None:
                return None

            def read(self) -> bytes:
                return body
        return R()

    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
    env = {f"HUE_BRIDGE_UI_KEY_{fake.bridgeid}": RAW_KEY}
    monkeypatch.setattr(inventory.os, "environ", env)
    rc = inventory.main(["--live", "--bridges", "192.0.2.122", "--insecure-tls", "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0
    assert seen and set(seen) == {"GET"}
    assert {m for m, _ in fake.calls} == {"GET"}
    assert len(fake.calls) == 3
    assert RAW_KEY not in out and FOREIGN_RAW not in out
    gt = json.loads(out)
    b = gt["bridges"][fake.bridgeid]
    assert b["capabilities"]["rules"]["available"] == 13
    assert b["counts"]["rules"] == 237 and b["zombies"] == 19


def test_live_missing_key_refuses() -> None:
    fake = FakeBridgeHTTP("192.0.2.201")
    with pytest.raises(SystemExit):
        inventory.from_live(["192.0.2.201"], lambda u: fake(u), {})
    assert {m for m, _ in fake.calls} == {"GET"}


def test_mutation_check_tokenisation_off_leaks(monkeypatch: pytest.MonkeyPatch) -> None:
    """Positive control: with tokenisation disabled the canaries DO reach the output."""
    fake = FakeBridgeHTTP("192.0.2.122")
    monkeypatch.setattr(inventory._LiveBridge, "_tokenise", lambda self, text, users: text)
    gt = inventory.from_live(["192.0.2.122"], lambda u: fake(u), {f"HUE_BRIDGE_UI_KEY_{fake.bridgeid}": RAW_KEY})
    text = inventory.dump_json(gt)
    assert FOREIGN_RAW in text
