"""Coordinator fault paths: synthetic state, real observer process, no bridge writes."""
from __future__ import annotations

import errno
import json
import subprocess
import sys
import uuid
from pathlib import Path

import pytest

from tests.compiler.test_coordinator_acceptance import NEW, setup_executor
from tests.compiler.test_coordinator_never_clean_finalization import NEW as ADOPTER, _adopting
from tests.harness import coordinator as c

RUN = str(uuid.UUID(int=120))
REPO = Path(__file__).resolve().parents[2]


@pytest.mark.parametrize("operation", ["acquire", "adopt"])
def test_archived_uuid_cannot_acquire_or_adopt(tmp_path, monkeypatch, capsys, operation):
    archived = tmp_path / "archive" / NEW
    archived.mkdir(parents=True)
    c.save(archived / "adopted", {"by": RUN})
    if operation == "adopt":
        old = c.Ownership(tmp_path, RUN)
        old.acquire()
        old.close()
    owner = c.Ownership(tmp_path, NEW)
    try:
        with pytest.raises(c.CoordinatorRefused, match="UUID already exists"):
            owner.acquire() if operation == "acquire" else owner.adopt(RUN)
    finally:
        owner.close()
    assert not (tmp_path / NEW).exists()
    monkeypatch.setattr(c, "ROOT", tmp_path)
    assert c.status(NEW) == 76
    assert json.loads(capsys.readouterr().out) == {"run": NEW, "adopted_by": RUN}


def test_execute_refuses_archived_uuid_before_acquiring(tmp_path, monkeypatch, capsys):
    stage = setup_executor(tmp_path, monkeypatch)
    archived = c.ROOT / "archive" / NEW
    archived.mkdir(parents=True)
    c.save(archived / "adopted", {"by": RUN})
    monkeypatch.setattr(c.Ownership, "exclude_legacy", lambda *args: pytest.fail("duplicate reached execution"))
    with pytest.raises(c.CoordinatorRefused, match="UUID already exists"):
        c.execute(NEW, ["tests/compiler/test_goldens.py"])
    assert not (c.ROOT / "active.json").exists()
    assert not (c.ROOT / NEW).exists()
    assert (stage / "web.key").exists()
    assert c.status(NEW) == 76
    assert json.loads(capsys.readouterr().out)["adopted_by"] == RUN


@pytest.mark.parametrize("fail", ["none", "disconnect", "read"])
def test_eof_releases_observer_even_when_disconnect_fails(tmp_path, monkeypatch, fail):
    owner = c.Ownership(tmp_path, RUN)
    owner.acquire()
    directory = tmp_path / RUN
    source = """import errno, sys
from pathlib import Path
from tests.harness import coordinator as c
c.ROOT = Path(sys.argv[1])
if sys.argv[3] == 'disconnect':
    def fail_disconnect(directory):
        raise OSError(errno.ENOSPC, 'injected disk full')
    c.disconnect = fail_disconnect
if sys.argv[3] == 'read':
    def fail_read(*args):
        raise OSError(errno.EIO, 'injected control read failure')
    c.os.read = fail_read
raise SystemExit(c.attach(sys.argv[2]))
"""
    child = subprocess.Popen([sys.executable, "-u", "-c", source, str(tmp_path), RUN, str(fail)],
                             cwd=REPO, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    try:
        try:
            out, err = child.communicate(timeout=5)
        except subprocess.TimeoutExpired:
            pytest.fail("EOF observer retained its lock after disconnect failed")
        assert child.returncode == 74, err.decode()
        assert not c.observer_alive(directory)
        if fail == "disconnect":
            result = json.loads(out)
            assert result["state"] == "disconnected-with-error"
            assert result["errno"] == errno.ENOSPC
        else:
            assert (directory / "disconnected").exists()
        monkeypatch.setattr(c, "require_owner", lambda *args: directory)
        with pytest.raises(c.CoordinatorRefused, match="disconnected"):
            with c.admitted("192.0.2.201", c.BRIDGE):
                pytest.fail("dead observer admitted a write")
    finally:
        if child.poll() is None:
            child.kill()
        child.communicate(timeout=5)
        owner.close()


@pytest.mark.parametrize("point", ["settle", "learn", "ok"])
def test_proxy_bookkeeping_keeps_intent_until_complete(tmp_path, monkeypatch, pki_dir, point):
    import httpx
    from tests.harness.recording_proxy import RecordingProxy

    owner = c.Ownership(tmp_path / "coord", RUN)
    owner.acquire()
    directory = owner.root / RUN
    monkeypatch.setattr(c, "require_owner", lambda *args: directory)
    log = tmp_path / "proxy.log"
    proxy = RecordingProxy(c.BRIDGE, "127.0.0.1", 443, pki_dir.ca, None, {"synthetic": "web"}, log)
    monkeypatch.setattr(proxy, "permit_create", lambda *args: (True, "test"))
    monkeypatch.setattr(proxy, "_view", lambda: {})
    monkeypatch.setattr(proxy, "_send", lambda *args: httpx.Response(200, json=[{"success": {"id": "111"}}]))
    real_open = Path.open
    hit = []

    def open_log(path, *args, **kwargs):
        if path == log and args and args[0] == "a" and len(proxy.lines) and not hit:
            # record() appends its line before opening; fail only the second log append (settle).
            if log.exists() and point == "settle":
                hit.append(point)
                raise OSError(errno.ENOSPC, "injected proxy log full")
        return real_open(path, *args, **kwargs)

    def learn(*args):
        hit.append(point)
        raise OSError(errno.ENOSPC, "injected receipt full")

    monkeypatch.setattr(Path, "open", open_log)
    if point == "learn":
        monkeypatch.setattr(proxy, "_learn_create", learn)
    try:
        method = "POST"  # synthetic transport installed above
        if point == "ok":
            assert proxy.forward(method, "/api/synthetic/sensors", b"{}")[0] == 200
            assert proxy.index.by
            assert not list(directory.glob("pending-*.json"))
        else:
            with pytest.raises(OSError):
                proxy.forward(method, "/api/synthetic/sensors", b"{}")
            assert hit == [point]
            assert list(directory.glob("pending-*.json")), "ack cleared intent before bookkeeping completed"
    finally:
        proxy.close()
        owner.close()


@pytest.mark.parametrize("point", ["archive", "source", "unlinked"])
def test_sync_failure_reports_actual_fence_state(tmp_path, monkeypatch, point):
    owner = _adopting(tmp_path)
    real_sync = c._sync_dir
    injected = []

    def sync(path):
        active = (tmp_path / "active.json").exists()
        target = (point == "archive" and path == tmp_path / "archive"
                  or point == "source" and path == tmp_path and active
                  or point == "unlinked" and path == tmp_path and not active)
        if target and not injected:
            injected.append(point)
            raise OSError(errno.EIO, "injected sync failure")
        real_sync(path)

    monkeypatch.setattr(c, "_sync_dir", sync)
    try:
        with pytest.raises(OSError):
            owner.finish(0)
        assert injected == [point], "fault did not reach target"
        result = json.loads((tmp_path / ADOPTER / "result.json").read_text())
        assert result["clean"] is False
        retained = (tmp_path / "active.json").exists()
        assert result["ownership_retained"] is retained
        assert retained == (point != "unlinked")
        assert ("ownership retained" if retained else "fence gone") in result["reason"]
    finally:
        owner.close()
