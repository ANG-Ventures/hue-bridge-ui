"""Coordinator adoption: deterministic, loopback fake bridge only.

  * adopt while the old executor is alive -> refused (it still holds owner.lock);
  * old executor dead with an unacknowledged intent -> refused, naming the intent;
  * old executor dead, every intent resolved -> the restore (the rig's own preflight over the
    run's persistent state) removes its canary resources and restores light 8, then archives it;
  * a stale client of the adopted run is told "adopted by <run>" and makes zero writes.
"""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
import uuid
from pathlib import Path

import pytest

from tests._fixtures import REPO
from tests.compiler.test_rig_guard import PRE, Drill, _launch, _light, _mid_golden, _standins, _tagged, _wait
from tests.compiler.test_rig_guard import drill  # noqa: F401  (fixture)
from tests.harness import coordinator as c

OLD, NEW = str(uuid.UUID(int=1)), str(uuid.UUID(int=2))

_HOLD = """
import sys,time
from pathlib import Path
from tests.harness.coordinator import Ownership,save
o=Ownership(Path(sys.argv[1]),sys.argv[2]); o.acquire()
if sys.argv[3]=='pending': save(Path(sys.argv[1])/sys.argv[2]/'pending-x.json',{'state':'admitted'})
print('owned',flush=True); time.sleep(120)
"""


def _old_executor(root: Path, pending: bool) -> subprocess.Popen[str]:
    p = subprocess.Popen([sys.executable, "-u", "-c", _HOLD, str(root), OLD, "pending" if pending else "-"],
                         cwd=REPO, stdout=subprocess.PIPE, text=True)
    assert p.stdout is not None and p.stdout.readline().strip() == "owned"
    return p


def _kill(p: subprocess.Popen[str]) -> None:
    p.kill()
    p.wait(timeout=10)


def test_adoption_observer_waits_for_asynchronous_successor_publication(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    """Live-reproduced: attach must not exit just because active still names OLD at submission."""
    c.save(tmp_path / "active.json", {"run": OLD})
    monkeypatch.setattr(c, "ROOT", tmp_path)
    monkeypatch.setattr(c.signal, "signal", lambda *args: None)
    stop = threading.Event()
    monkeypatch.setattr(c.os, "read", lambda *args: stop.wait(5) and b"")
    monkeypatch.setattr(c.sys, "stdin", open(os.devnull))

    def publish() -> None:
        time.sleep(0.1)
        (tmp_path / NEW).mkdir()
        c.save(tmp_path / NEW / "result.json", {"run": NEW, "clean": True})

    thread = threading.Thread(target=publish)
    thread.start()
    try:
        assert c.attach(NEW) == 0
        assert json.loads(capsys.readouterr().out)["run"] == NEW
    finally:
        thread.join()
        stop.set()


def test_adopt_refused_while_the_old_executor_is_alive(tmp_path: Path) -> None:
    p = _old_executor(tmp_path, pending=False)
    try:
        with pytest.raises(c.CoordinatorRefused, match="still alive"):
            c.Ownership(tmp_path, NEW).adopt(OLD)
        assert not (tmp_path / OLD / "adopted").exists() and not (tmp_path / NEW).exists()
    finally:
        _kill(p)


def test_adopt_refused_with_a_reason_while_an_intent_is_unacknowledged(tmp_path: Path) -> None:
    _kill(_old_executor(tmp_path, pending=True))
    with pytest.raises(c.CoordinatorRefused, match="unacknowledged intent pending-x.json"):
        c.Ownership(tmp_path, NEW).adopt(OLD)
    # nothing settled: the intent, the active record and the old run all stay
    assert (tmp_path / OLD / "pending-x.json").exists()
    assert json.loads((tmp_path / "active.json").read_text())["run"] == OLD
    assert not (tmp_path / OLD / "adopted").exists()


def test_adopt_after_sigkill_restores_bridge_and_light_then_archives(drill: Drill, tmp_path: Path,  # noqa: F811
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    root = tmp_path / "coord"
    base = _tagged(drill.rb)
    p, log = _launch(drill, "24_warn", "kill9")
    _wait(lambda: _mid_golden(drill.rb), "golden 24 mid-run", p, log)
    os.kill(p.pid, signal.SIGKILL)
    p.wait(30)
    dirty = (sorted(set(_tagged(drill.rb)) - set(base)), _standins(drill.rb), _light(drill.rb))
    assert dirty[0] and dirty[1] and dirty[2] != PRE, dirty  # the kill left real dirt
    _kill(_old_executor(root, pending=False))  # its coordinator owner is gone too, intents resolved

    owner = c.Ownership(root, NEW)
    owner.adopt(OLD)
    monkeypatch.chdir(REPO)
    env = dict(drill.env, HUE_BRIDGE_UI_RIG_RESTORE_ONLY="1")
    try:
        code = c.run_owned(owner, c.RESTORE_ARGS, env, tmp_path / "restore.log")
    finally:
        owner.close()
    text = (tmp_path / "restore.log").read_text()
    assert code == 0, text[-3000:]
    assert _light(drill.rb) == PRE, text[-3000:]
    assert sorted(set(_tagged(drill.rb)) - set(base)) == [] and _standins(drill.rb) == [], text[-3000:]
    assert not (drill.sdir / "light-8.json").exists()
    assert json.loads((root / NEW / "result.json").read_text())["clean"]
    assert not (root / "active.json").exists() and not (root / OLD).exists()
    assert c.adopted_by(root, OLD) == NEW  # archived, still answerable on reconnect
    print(f"\nadopt drill: killed run left tagged {dirty[0]}, standins {dirty[1]}, light {dirty[2]}; "
          f"after adopt+restore: light {_light(drill.rb)}, tagged 0, standins 0")


def test_stale_client_after_adoption_is_told_and_makes_zero_writes(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch,
                                                                    capsys: pytest.CaptureFixture[str]) -> None:
    _kill(_old_executor(tmp_path, pending=False))
    owner = c.Ownership(tmp_path, NEW)
    owner.adopt(OLD)
    try:
        monkeypatch.setattr(c, "ROOT", tmp_path)
        monkeypatch.setenv("HUE_BRIDGE_UI_COORDINATOR_RUN", OLD)
        monkeypatch.setenv("HUE_BRIDGE_UI_COORDINATOR_FD", "0")
        with pytest.raises(c.CoordinatorRefused, match=f"adopted by {NEW}"):
            c.require_owner("192.0.2.201", c.BRIDGE)
        from tests.harness.canary import CanaryPlanter
        with pytest.raises(c.CoordinatorRefused, match=f"adopted by {NEW}"):
            CanaryPlanter("192.0.2.201", c.BRIDGE, tmp_path / "no-key")  # refused before any key read
        # a writer that already passed require_owner() is refused inside the admission gate
        monkeypatch.setattr(c, "require_owner", lambda host, bridge: tmp_path / OLD)
        with pytest.raises(c.CoordinatorRefused, match="adopted; admission closed"):
            with c.admitted("192.0.2.201", c.BRIDGE):
                pytest.fail("a stale client was admitted")
        assert not list((tmp_path / OLD).glob("pending-*.json"))
        assert c.attach(OLD) == 76 and c.status(OLD) == 76
        out = capsys.readouterr().out
        assert out.count(f'"adopted_by": "{NEW}"') == 2
    finally:
        owner.close()
