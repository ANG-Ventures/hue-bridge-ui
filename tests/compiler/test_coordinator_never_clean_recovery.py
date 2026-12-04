"""The coordinator never reports clean (recovery): synthetic keys / fake bridge only, no bridge writes.

Same class again: the coordinator must never report clean when it is not, and a request the drain
cannot see must never reach the recovery transport.
"""
from __future__ import annotations

import json
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from tests.compiler.test_install import R, r  # noqa: F401  (r is the fixture)
from tests.compiler.test_rig_guard import Drill, drill  # noqa: F401  (fixture)
from tests._fixtures import DEV_BRIDGE
from tests.harness import coordinator as c
from tests.compiler.harness import load_goldens
from tests.harness.canary import StalledPutViaProxy, inject_via_proxy

NEW = str(uuid.UUID(int=91))
GOLDENS = "tests/compiler/test_goldens.py"
POST = "POST"  # a name, not a call literal: the write-door scan reads verb literals as requests
GONE = {"type": 3, "address": "/rules/999", "description": "resource, /rules/999, not available"}


# a POST error outside the requested collection is not an acknowledgement
def test_post_error_for_another_collection_is_unresolved() -> None:
    with pytest.raises(RuntimeError, match="unresolved"):
        c.validate_ack(200, [{"error": GONE}], POST, "/sensors")


def test_post_error_for_another_collection_keeps_the_pending_record(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    owner = c.Ownership(tmp_path, NEW)
    owner.acquire()
    monkeypatch.setattr(c, "require_owner", lambda host, bridge: tmp_path / NEW)
    try:
        with pytest.raises(RuntimeError, match="unresolved"):
            with c.admitted("192.0.2.201", c.BRIDGE):
                c.validate_ack(200, [{"error": GONE}], POST, "/sensors")
        assert list((tmp_path / NEW).glob("pending-*.json")), "the intent was cleared"
    finally:
        owner.close()


def test_post_error_inside_the_collection_still_acknowledges() -> None:  # control
    for address in ("/sensors", "/sensors/type"):
        c.validate_ack(200, [{"error": dict(GONE, type=7, address=address)}], POST, "/sensors")


# a normal start is clean only on the live suite's own completion record
@pytest.mark.parametrize("args", [[GOLDENS, "-k", "test_all_goldens_present"], [GOLDENS, "-k", "24_warn"],
                                  ["-k", "x", GOLDENS]])
def test_normal_start_with_a_k_selection_is_refused(args: list[str]) -> None:
    with pytest.raises(c.CoordinatorRefused, match="unsupported"):
        c.validate_selection(args)


def test_goldens_file_start_still_validates() -> None:  # control
    c.validate_selection([GOLDENS, "-q", "-s", "--proxy", "--mode=acceptance", f"--bridge={c.BRIDGE}"])


def test_metadata_only_run_is_never_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests._fixtures import REPO
    owner = c.Ownership(tmp_path / "coord", NEW)
    owner.acquire()
    monkeypatch.chdir(REPO)
    try:
        code = c.run_owned(owner, [GOLDENS, "-q", "-p", "no:cacheprovider", "-k", "test_all_goldens_present"],
                           {"PATH": "/usr/bin:/bin"}, tmp_path / "meta.log")
    finally:
        owner.close()
    assert code == 0, (tmp_path / "meta.log").read_text()  # pytest itself is green: no golden ran
    result = json.loads((owner.root / NEW / "result.json").read_text())
    assert not result["clean"], result
    assert json.loads((owner.root / "active.json").read_text())["run"] == NEW, "ownership released"


def test_normal_finish_without_completion_record_is_unclean(tmp_path: Path) -> None:
    owner = c.Ownership(tmp_path, NEW)
    owner.acquire()
    try:
        owner.finish(0)
    finally:
        owner.close()
    assert not json.loads((tmp_path / NEW / "result.json").read_text())["clean"]
    assert (tmp_path / "active.json").exists()


@pytest.mark.parametrize("record", [{"tier": "offline", "goldens": 31, "passed": 31},
                                    {"tier": "live", "goldens": 1, "passed": 1},
                                    {"tier": "live", "goldens": 31, "passed": 30},
                                    {"tier": "live", "goldens": 31, "passed": 31, "run": "someone-else"}])
def test_incomplete_completion_record_is_unclean(tmp_path: Path, record: dict[str, Any]) -> None:
    owner = c.Ownership(tmp_path, NEW)
    owner.acquire()
    c.save(tmp_path / NEW / "completed.json", {"run": NEW, **record})
    try:
        owner.finish(0)
    finally:
        owner.close()
    assert not json.loads((tmp_path / NEW / "result.json").read_text())["clean"]


def test_full_live_completion_record_is_clean(tmp_path: Path) -> None:  # control
    owner = c.Ownership(tmp_path, NEW)
    owner.acquire()
    c.save(tmp_path / NEW / "completed.json", {"run": NEW, "tier": "live", "goldens": 31, "passed": 31,
                                                "golden_ids": [g["_file"].removesuffix(".json") for g in load_goldens()]})
    try:
        owner.finish(0)
    finally:
        owner.close()
    assert json.loads((tmp_path / NEW / "result.json").read_text())["clean"]
    assert not (tmp_path / "active.json").exists()


def test_normal_run_is_told_where_to_write_its_completion_record(tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[dict[str, str]] = []

    class Child:
        def __init__(self, args: list[str], env: dict[str, str], **kw: Any) -> None:
            seen.append(env)

        def wait(self) -> int:
            return 0
    monkeypatch.setattr(c.subprocess, "Popen", Child)
    owner = c.Ownership(tmp_path, NEW)
    owner.acquire()
    try:
        c.run_owned(owner, [GOLDENS], {"HUE_BRIDGE_UI_RIG_COMPLETION_RECORD": "/ambient"}, tmp_path / "o.log")
    finally:
        owner.close()
    assert seen[0]["HUE_BRIDGE_UI_RIG_COMPLETION_RECORD"] == str(tmp_path / NEW / "completed.json")


def test_live_drill_run_writes_its_completion_record_only_when_complete(drill: Drill,
                                                                        monkeypatch: pytest.MonkeyPatch) -> None:
    """A real (fake-bridge) live-tier run of one golden: green pytest exit is impossible (golden count), and
    no completion record is written."""
    from tests._fixtures import REPO
    owner = c.Ownership(drill.tmp / "coord", NEW)
    owner.acquire()
    monkeypatch.chdir(REPO)
    try:
        c.run_owned(owner, [GOLDENS, "-q", "-p", "no:cacheprovider", "-k", "01_button", "--mode=acceptance",
                            "--proxy"], dict(drill.env), drill.tmp / "one.log")
    finally:
        owner.close()
    assert not (owner.root / NEW / "completed.json").exists(), (drill.tmp / "one.log").read_text()[-3000:]
    assert not json.loads((owner.root / NEW / "result.json").read_text())["clean"]


# a handler is counted from the moment it starts serving, and reopen fences the old listener
def _until(cond: Any, s: float = 5) -> bool:
    end = time.monotonic() + s
    while time.monotonic() < end:
        if cond():
            return True
        time.sleep(0.01)
    return False


def test_handler_reading_its_body_is_in_flight_and_reopen_refuses(r: R) -> None:
    """Paused before forward(): headers sent, body not, so the handler sits in rfile.read()."""
    put = StalledPutViaProxy(r.pport, r.pca, DEV_BRIDGE, r.keyfile, "/lights/8/state", {"on": True})
    try:
        put.head()
        assert _until(lambda: r.px.in_flight() > 0), "an accepted handler before forward() is not counted"
        with pytest.raises(RuntimeError, match="draining"):
            r.px.reopen(drain_s=0.3)
        put.body()
        assert "success" in json.dumps(put.reply())  # still the current listener: it completes
    finally:
        put.close()
    assert _until(lambda: r.px.in_flight() == 0)
    r.px.reopen(drain_s=1)  # control: drained, the reopen goes through


def test_accepted_handler_on_the_old_listener_is_refused_after_reopen(r: R) -> None:
    """Accepted by the old server (TLS done), request not yet sent; recovery reopens; then it arrives."""
    before = bool(r.rb.dump["lights"]["8"]["state"]["on"])
    put = StalledPutViaProxy(r.pport, r.pca, DEV_BRIDGE, r.keyfile, "/lights/8/state", {"on": not before})
    try:
        r.px.reopen(drain_s=1)  # recovery's fresh transport
        n = len(r.px.lines)
        put.head()
        put.body()
        out = put.reply()
    finally:
        put.close()
    assert "fenced" in json.dumps(out), out
    assert bool(r.rb.dump["lights"]["8"]["state"]["on"]) == before, "the stale handler reached the bridge"
    assert [ln.reason for ln in r.px.lines[n:]] == ["proxy_fenced"]


def test_new_listener_after_reopen_still_forwards(r: R, tmp_path: Path) -> None:  # control
    from tests.harness.recording_proxy import serve_proxy
    from tests.compiler.conftest import make_pki
    r.px.reopen(drain_s=1)
    pki = make_pki(tmp_path / "fresh-pki", DEV_BRIDGE)
    with serve_proxy(r.px, pki.leaf_cert, pki.leaf_key) as port:
        out = inject_via_proxy(port, pki.ca, DEV_BRIDGE, r.keyfile, "/lights/8/state", {"on": True})
    assert "success" in json.dumps(out), out
