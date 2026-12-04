"""Observer and POST-error cases: synthetic state / fake bridge only, no bridge writes.

A replacement observer must never make observer_alive() true for an already-attached run.
A POST error naming an existing resource of the collection is not an acknowledgement.
"""
from __future__ import annotations

import subprocess
import sys
import time
import uuid
from pathlib import Path

import pytest

from tests.harness import coordinator as c

REPO = Path(__file__).resolve().parents[2]
RUN = str(uuid.UUID(int=101))
POST = "POST"  # a name, not a call literal: the write-door scan reads verb literals as requests
_OBSERVER = """import sys
from pathlib import Path
from tests.harness import coordinator as c
c.ROOT = Path(sys.argv[1])
try:
    raise SystemExit(c.attach(sys.argv[2]))
except c.CoordinatorRefused as exc:
    print(f"refused: {exc}", file=sys.stderr, flush=True)
    raise SystemExit(73)
"""


def _observer(root: Path) -> subprocess.Popen[bytes]:
    # stdin held open: EOF would fence on its own; the replacement must not depend on that
    return subprocess.Popen([sys.executable, "-u", "-c", _OBSERVER, str(root), RUN], cwd=REPO,
                            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)


def _until(predicate: object, seconds: float = 10.0) -> bool:
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if predicate():  # type: ignore[operator]
            return True
        time.sleep(0.05)
    return False


def _stop(p: subprocess.Popen[bytes]) -> None:
    if p.poll() is None:
        p.kill()
    p.wait(timeout=10)
    if p.stdin is not None:
        p.stdin.close()


# one observer per run; a dead one latches `disconnected` before any replacement inspects
def test_replacement_observer_cannot_hide_a_sigkilled_observer(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = c.Ownership(tmp_path, RUN)
    owner.acquire()
    directory = tmp_path / RUN
    monkeypatch.setattr(c, "require_owner", lambda host, bridge: directory)
    first = _observer(tmp_path)
    second: subprocess.Popen[bytes] | None = None
    try:
        assert _until(lambda: (directory / "attached").exists() and c.observer_alive(directory))
        with c.admitted("192.0.2.201", c.BRIDGE):  # control: the live observer admits
            pass
        first.kill()  # SIGKILL between writes: no handler runs, nothing is fenced by O1 itself
        first.wait(timeout=10)
        second = _observer(tmp_path)
        _until(lambda: second.poll() is not None or c.observer_alive(directory), 5.0)
        time.sleep(0.3)  # give an (incorrectly) admitted replacement time to settle on the lock
        with pytest.raises(c.CoordinatorRefused, match="disconnected"):
            with c.admitted("192.0.2.201", c.BRIDGE):
                pytest.fail("a replacement observer re-opened admission after a SIGKILL")
        assert (directory / "disconnected").exists()
        assert not list(directory.glob("pending-*.json"))
        assert second.wait(timeout=10) == 73, "a second attach on an attached run must be refused"
    finally:
        _stop(first)
        if second is not None:
            _stop(second)
        owner.close()


def test_second_attach_while_the_first_observer_lives_is_refused(tmp_path: Path,
                                                                 monkeypatch: pytest.MonkeyPatch) -> None:
    owner = c.Ownership(tmp_path, RUN)
    owner.acquire()
    directory = tmp_path / RUN
    monkeypatch.setattr(c, "require_owner", lambda host, bridge: directory)
    first = _observer(tmp_path)
    second: subprocess.Popen[bytes] | None = None
    try:
        assert _until(lambda: (directory / "attached").exists() and c.observer_alive(directory))
        second = _observer(tmp_path)
        assert second.wait(timeout=10) == 73
        assert not (directory / "disconnected").exists()  # the live first observer is not fenced by it
        with c.admitted("192.0.2.201", c.BRIDGE):  # control: still admitted under O1
            pass
    finally:
        _stop(first)
        if second is not None:
            _stop(second)
        owner.close()


def test_first_attach_still_registers(tmp_path: Path) -> None:  # control
    owner = c.Ownership(tmp_path, RUN)
    owner.acquire()
    first = _observer(tmp_path)
    try:
        assert _until(lambda: (tmp_path / RUN / "attached").exists() and c.observer_alive(tmp_path / RUN))
        assert first.poll() is None
    finally:
        _stop(first)
        owner.close()


# only the bare collection or a parameter path of the create acknowledges a POST
EXISTING = {"type": 3, "address": "/sensors/999", "description": "resource, /sensors/999, not available"}


@pytest.mark.parametrize("address", ["/sensors/999", "/sensors/999/config", "/sensors/1", "/sensors/00"])
def test_post_error_for_an_existing_resource_is_unresolved(address: str) -> None:
    with pytest.raises(RuntimeError, match="unresolved"):
        c.validate_ack(200, [{"error": dict(EXISTING, address=address)}], POST, "/sensors")


def test_post_error_for_an_existing_resource_keeps_the_pending_record(tmp_path: Path,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    owner = c.Ownership(tmp_path, RUN)
    owner.acquire()
    monkeypatch.setattr(c, "require_owner", lambda host, bridge: tmp_path / RUN)
    try:
        with pytest.raises(RuntimeError, match="unresolved"):
            with c.admitted("192.0.2.201", c.BRIDGE):
                c.validate_ack(200, [{"error": EXISTING}], POST, "/sensors")
        assert list((tmp_path / RUN).glob("pending-*.json")), "the intent was cleared"
    finally:
        owner.close()


@pytest.mark.parametrize("address", ["/sensors", "/sensors/", "/sensors/config", "/sensors/type",
                                     "/rules/conditions", "/rules/actions"])
def test_post_error_on_the_collection_or_a_parameter_path_acknowledges(address: str) -> None:  # control
    path = "/" + address.strip("/").split("/")[0]
    c.validate_ack(200, [{"error": dict(EXISTING, type=7, address=address)}], POST, path)
