"""The coordinator never reports clean (drain): synthetic keys / fake bridge only, no bridge writes.

Same class as the finalization cases: the coordinator must never report clean when it is not, and a refused or draining
party must never touch what the live one owns.
"""
from __future__ import annotations

import os
import threading
import time
import uuid
from pathlib import Path
from typing import Any

import pytest

from tests.compiler.test_coordinator_acceptance import setup_executor
from tests.compiler.test_install import R, r  # noqa: F401  (r is the fixture)
from tests.compiler.test_rig_guard import Drill, drill, planter_rb  # noqa: F401  (fixtures)
from tests._fixtures import DEV_BRIDGE
from tests.fakebridge import PKI
from tests.harness import coordinator as c
from tests.harness.canary import RigLease, inject_via_proxy

OLD, NEW = str(uuid.UUID(int=81)), str(uuid.UUID(int=82))
GOLDENS = "tests/compiler/test_goldens.py"
RESTORE = "tests/compiler/test_rig_restore.py"


class _Child:
    def __init__(self, args: list[str], env: dict[str, str], **kw: Any) -> None:
        _Child.seen = (args, env)

    def wait(self) -> int:
        return 0

    seen: tuple[list[str], dict[str, str]] = ([], {})


def _run_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: c.Ownership, env: dict[str, str],
             args: list[str]) -> dict[str, str]:
    monkeypatch.setattr(c.subprocess, "Popen", _Child)
    try:
        c.run_owned(owner, args, env, tmp_path / "out.log")
    finally:
        owner.close()
    return _Child.seen[1]


# ambient HUE_BRIDGE_UI_RIG_* control never reaches a supervised run
def test_ambient_restore_only_never_reaches_a_normal_start(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = c.Ownership(tmp_path / "coord", NEW)
    owner.acquire()
    ambient = dict(os.environ, HUE_BRIDGE_UI_RIG_RESTORE_ONLY="1", HUE_BRIDGE_UI_RIG_RESTORE_RECORD=str(tmp_path / "x.json"),
                   HUE_BRIDGE_UI_RIG_LEASE_HEARTBEAT_S="0.2", HUE_BRIDGE_UI_RIG_STATE_DIR=str(tmp_path / "state"))
    env = _run_env(tmp_path, monkeypatch, owner, ambient, [GOLDENS])
    assert "HUE_BRIDGE_UI_RIG_RESTORE_ONLY" not in env, "a normal start would skip the golden-count check"
    assert "HUE_BRIDGE_UI_RIG_RESTORE_RECORD" not in env and "HUE_BRIDGE_UI_RIG_LEASE_HEARTBEAT_S" not in env
    assert env["HUE_BRIDGE_UI_RIG_STATE_DIR"] == str(tmp_path / "state")  # the executor's own, set explicitly


def test_ambient_restore_only_cannot_clean_a_single_golden(drill: Drill, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests._fixtures import REPO
    owner = c.Ownership(drill.tmp / "coord", NEW)
    owner.acquire()
    monkeypatch.chdir(REPO)
    env = dict(drill.env, HUE_BRIDGE_UI_RIG_RESTORE_ONLY="1")
    try:
        code = c.run_owned(owner, [GOLDENS, "-q", "-k", "01_button", "--mode=acceptance", "--proxy"],
                           env, drill.tmp / "golden.log")
    finally:
        owner.close()
    import json
    assert code != 0, (drill.tmp / "golden.log").read_text()
    assert not json.loads((owner.root / NEW / "result.json").read_text())["clean"]
    assert (owner.root / "active.json").exists()


def test_execute_builds_the_child_env_from_its_own_flags_only(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.compiler.test_coordinator_acceptance import NEW as STAGED
    setup_executor(tmp_path, monkeypatch)
    monkeypatch.setenv("HUE_BRIDGE_UI_RIG_RESTORE_ONLY", "1")
    monkeypatch.setenv("HUE_BRIDGE_UI_RIG_STATE_DIR", "/ambient")
    real = c.Ownership.acquire

    def acquire(self: c.Ownership) -> int:
        fd = real(self)
        c.save(self.root / self.run / "attached", {"state": "client attached"})
        return fd

    seen: list[dict[str, str]] = []
    monkeypatch.setattr(c.Ownership, "acquire", acquire)
    monkeypatch.setattr(c, "run_owned", lambda owner, a, env, log: seen.append(env) or 0)
    c.execute(STAGED, [GOLDENS])
    assert "HUE_BRIDGE_UI_RIG_RESTORE_ONLY" not in seen[0]
    assert seen[0]["HUE_BRIDGE_UI_RIG_STATE_DIR"] == str(c.ROOT / "rig-state")


def test_adoption_sets_its_restore_flags_itself(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:  # control
    root = tmp_path / "coord"
    old = c.Ownership(root, OLD)
    old.acquire()
    old.close()
    owner = c.Ownership(root, NEW)
    owner.adopt(OLD)
    env = _run_env(tmp_path, monkeypatch, owner, {"PATH": os.environ["PATH"]}, c.RESTORE_ARGS)
    assert env["HUE_BRIDGE_UI_RIG_RESTORE_ONLY"] == "1"
    assert env["HUE_BRIDGE_UI_RIG_RESTORE_RECORD"] == str(root / NEW / c.RESTORE_RECORD)


# a normal start selects only the goldens; the restore file is the adoption's alone
@pytest.mark.parametrize("args", [[RESTORE], [GOLDENS, RESTORE], [RESTORE, "--mode=acceptance"]])
def test_normal_start_selecting_the_restore_file_is_refused(args: list[str]) -> None:
    with pytest.raises(c.CoordinatorRefused, match="unsupported"):
        c.validate_selection(args)


def test_restore_file_start_refused_before_any_execution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.compiler.test_coordinator_acceptance import NEW as STAGED
    stage = setup_executor(tmp_path, monkeypatch)
    monkeypatch.setattr(c.Ownership, "acquire", lambda self: pytest.fail("restore-file start acquired ownership"))
    monkeypatch.setattr(c, "run_owned", lambda *a: pytest.fail("restore-file start executed"))
    with pytest.raises(c.CoordinatorRefused, match="unsupported"):
        c.execute(STAGED, [RESTORE])
    assert (stage / "web.key").exists()


def test_goldens_start_still_validates() -> None:  # control
    c.validate_selection([GOLDENS + "::test_golden[24_warn_dim_then_off]", "--mode=acceptance", f"--bridge={c.BRIDGE}"])


# a RigLease that never took the record lock never writes or deletes the record
def _lease(env: Any, pki: PKI) -> RigLease:
    _, _, tmp, port = env
    (tmp / "host-a").mkdir(exist_ok=True)
    return RigLease("127.0.0.1", DEV_BRIDGE, tmp / "canary.key", tmp / "host-a" / "lease.json",
                    ca=pki.ca, port=port, heartbeat_s=30, request_s=45.0)


def test_refused_contender_release_leaves_the_holders_record(planter_rb: Any, pki_dir: PKI) -> None:
    a = _lease(planter_rb, pki_dir).acquire()
    try:
        before = a.record.read_text()
        b = _lease(planter_rb, pki_dir)
        with pytest.raises(RuntimeError, match="holds the rig lease record"):
            b.acquire()
        b.release()
        assert a.record.exists(), "a refused contender's release() deleted the holder's record"
        assert a.record.read_text() == before
        assert a.fence() is None
    finally:
        a.release()
    assert not a.record.exists()  # control: the holder's own release still clears it


def test_never_acquired_release_never_touches_the_record(planter_rb: Any, pki_dir: PKI) -> None:
    lease = _lease(planter_rb, pki_dir)
    lease.record.write_text('{"uniqueid": "someone-else"}')
    lease.release()
    assert lease.record.read_text() == '{"uniqueid": "someone-else"}'
    assert lease.fence() is not None


# a mutating forward is in flight from entry (before _view()/permit()) to completion
def test_handler_paused_in_permit_is_in_flight_and_reopen_refuses(r: R) -> None:
    entered, go = threading.Event(), threading.Event()
    real = r.px.permit

    def paused(*a: Any, **k: Any) -> Any:
        entered.set()
        assert go.wait(10)
        return real(*a, **k)
    r.px.permit = paused  # type: ignore[method-assign]
    out: list[Any] = []
    t = threading.Thread(target=lambda: out.append(
        inject_via_proxy(r.pport, r.pca, DEV_BRIDGE, r.keyfile, "/lights/8/state", {"on": True})))
    t.start()
    try:
        assert entered.wait(5)
        assert r.px.in_flight() > 0, "a handler inside permit() is not counted"
        with pytest.raises(RuntimeError, match="draining"):
            r.px.reopen(drain_s=0.3)
    finally:
        go.set()
        t.join(10)
    assert r.px.in_flight() == 0
    r.px.reopen(drain_s=1)  # control: drained, the reopen goes through


def test_new_forward_during_reopen_drain_is_refused(r: R) -> None:
    entered, go = threading.Event(), threading.Event()
    real = r.px.permit

    def paused(*a: Any, **k: Any) -> Any:
        if not entered.is_set():
            entered.set()
            assert go.wait(10)
        return real(*a, **k)
    r.px.permit = paused  # type: ignore[method-assign]
    t = threading.Thread(target=lambda: inject_via_proxy(r.pport, r.pca, DEV_BRIDGE, r.keyfile, "/lights/8/state",
                                                         {"on": True}))
    t.start()
    errs: list[BaseException] = []
    ro = threading.Thread()

    def reopen() -> None:
        try:
            r.px.reopen(drain_s=5)
        except BaseException as e:  # noqa: BLE001
            errs.append(e)
    try:
        assert entered.wait(5)
        ro = threading.Thread(target=reopen)
        ro.start()
        deadline = time.monotonic() + 5
        while not getattr(r.px, "_draining", False) and time.monotonic() < deadline:
            time.sleep(0.01)
        n = len(r.px.lines)
        reply = inject_via_proxy(r.pport, r.pca, DEV_BRIDGE, r.keyfile, "/lights/8/state", {"on": False})
        assert "draining" in str(reply), reply
        assert [ln.reason for ln in r.px.lines[n:]] == ["proxy_draining"]
    finally:
        go.set()
        t.join(10)
        if ro.ident is not None:
            ro.join(10)
    assert errs == [] and r.px.in_flight() == 0
