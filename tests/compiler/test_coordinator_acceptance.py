"""Expanded coordinator acceptance regressions: no live credentials or bridge writes."""
from __future__ import annotations

import fcntl
import json
import os
import time
import uuid
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from tests.harness import coordinator as c

OLD, NEW = str(uuid.UUID(int=41)), str(uuid.UUID(int=42))


def test_failed_successor_reservation_does_not_publish_adoption(tmp_path):
    owner = c.Ownership(tmp_path, OLD)
    owner.acquire()
    owner.close()
    (tmp_path / NEW).mkdir()
    c.save(tmp_path / NEW / 'result.json', {'clean': True})
    with pytest.raises(FileExistsError):
        c.Ownership(tmp_path, NEW).adopt(OLD)
    assert c.adopted_by(tmp_path, OLD) is None
    assert json.loads((tmp_path / 'active.json').read_text())['run'] == OLD


def setup_executor(tmp_path, monkeypatch):
    monkeypatch.setattr(c, 'ROOT', tmp_path / 'coord')
    monkeypatch.setattr(c, 'LEGACY', tmp_path / 'legacy')
    monkeypatch.setattr(c, 'CODE', Path.cwd())
    monkeypatch.setattr(c.socket, 'gethostname', lambda: c.EXECUTOR.hostname.lower())
    monkeypatch.setattr(c.Path, 'home', classmethod(lambda cls: Path(c.EXECUTOR.home)))
    stage = c.ROOT / 'staged' / NEW
    stage.mkdir(parents=True)
    for key in ('web.key', 'canary.key'):
        (stage / key).write_text('synthetic')
        (stage / key).chmod(0o600)
    return stage


def test_legacy_lock_blocks_before_new_owner(tmp_path, monkeypatch):
    setup_executor(tmp_path, monkeypatch)
    c.LEGACY.mkdir()
    fd = os.open(c.LEGACY / 'rig.lock', os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    monkeypatch.setattr(c.Ownership, 'acquire', lambda self: pytest.fail('new owner admitted despite legacy owner'))
    try:
        with pytest.raises(c.CoordinatorRefused, match='legacy'):
            c.execute(NEW, ['tests/compiler/test_goldens.py'])
    finally:
        os.close(fd)


def test_unsupported_selection_refused_before_ownership_or_keys_removed(tmp_path, monkeypatch):
    stage = setup_executor(tmp_path, monkeypatch)
    monkeypatch.setattr(c.Ownership, 'acquire', lambda self: pytest.fail('unsupported run acquired ownership'))
    with pytest.raises(c.CoordinatorRefused, match='unsupported'):
        c.execute(NEW, ['tests/e2e/test_phase2.py', '--mode=acceptance', '--proxy'])
    # A refused invocation does not own staged keys.
    assert (stage / 'web.key').exists()


@pytest.mark.parametrize('reply', [[{'success': None}], [{'success': {}}], [{'error': {}}], [{'error': None}]])
def test_canary_malformed_delete_retains_pending_and_dependencies(tmp_path, monkeypatch, pki_dir, reply):
    from tests.harness.canary import CanaryPlanter
    owner = c.Ownership(tmp_path, OLD)
    owner.acquire()
    directory = tmp_path / OLD
    monkeypatch.setattr(c, 'require_owner', lambda *args: directory)
    key = tmp_path / 'synthetic.key'
    key.write_text('synthetic')
    planter = CanaryPlanter('127.0.0.1', c.BRIDGE, key, ca=pki_dir.ca)
    planter._http.close()
    calls = []
    def send(request):
        if request.method == 'GET':  # the identity read before the delete: still ours
            return httpx.Response(200, json={'name': 'x', 'owner': 'synthetic', 'conditions': [], 'actions': []})
        calls.append(request.method)
        return httpx.Response(200, json=reply)
    planter._http = httpx.Client(transport=httpx.MockTransport(send))
    for cls, rid in (('sensors', '111'), ('rules', '128')):
        planter.rows[(cls, rid)] = {'cls': cls, 'field': 'uniqueid' if cls == 'sensors' else 'name', 'value': 'x',
                                    'nonce': 'n', 'links': None}
    try:
        assert planter.cleanup()
        assert planter.created == [('sensors', '111'), ('rules', '128')]
        assert calls == ['DELETE']
        assert len(list(directory.glob('pending-*.json'))) == 1
    finally:
        planter._http.close()
        owner.close()


@pytest.mark.parametrize('reply', [[{'success': {}}], [{'success': {'id': []}}], [{'error': {}}]])
def test_proxy_malformed_create_retains_pending(tmp_path, monkeypatch, pki_dir, reply):
    from tests.harness.recording_proxy import RecordingProxy
    owner = c.Ownership(tmp_path, OLD)
    owner.acquire()
    monkeypatch.setattr(c, 'require_owner', lambda *args: tmp_path / OLD)
    proxy = RecordingProxy(c.BRIDGE, '127.0.0.1', 443, pki_dir.ca, None, {'synthetic': 'web'}, tmp_path / 'proxy.log')
    monkeypatch.setattr(proxy, 'permit_create', lambda *args: (True, 'test'))
    monkeypatch.setattr(proxy, '_view', lambda: {})  # pre-create read (ID_POISONED); no bridge here
    monkeypatch.setattr(proxy, '_send', lambda *args: httpx.Response(200, json=reply))
    try:
        with pytest.raises(RuntimeError, match='unresolved'):
            method = 'POST'  # synthetic _send is installed above; no network transport
            proxy.forward(method, '/api/synthetic/rules', b'{}')
        assert len(list((tmp_path / OLD).glob('pending-*.json'))) == 1
        assert proxy.index.by == {}
    finally:
        proxy.close()
        owner.close()


def test_existing_observer_notices_adoption(tmp_path, monkeypatch, capsys):
    directory = tmp_path / OLD
    directory.mkdir()
    monkeypatch.setattr(c, 'ROOT', tmp_path)
    monkeypatch.setattr(c.signal, 'signal', lambda *args: None)
    monkeypatch.setattr(c.threading, 'Thread', lambda **kwargs: SimpleNamespace(start=lambda: None))
    class Clock:
        def __init__(self): self.count = 0
        def wait(self, seconds):
            self.count += 1
            if self.count == 1:
                c.save(directory / 'adopted', {'by': NEW})
            assert self.count < 4, 'observer hung after adoption'
            return False
    monkeypatch.setattr(c.threading, 'Event', Clock)
    assert c.attach(OLD) == 76
    assert json.loads(capsys.readouterr().out)['adopted_by'] == NEW


def test_release_transport_exception_unlocks_record_and_retains_it(tmp_path, monkeypatch, pki_dir):
    from tests.harness.canary import RigLease
    key = tmp_path / 'synthetic.key'
    key.write_text('synthetic')
    lease = RigLease('127.0.0.1', c.BRIDGE, key, tmp_path / 'lease.json', ca=pki_dir.ca)
    fd = os.open(tmp_path / 'lease.json.lock', os.O_RDWR | os.O_CREAT, 0o600)
    fcntl.flock(fd, fcntl.LOCK_EX)
    lease._lock_fd = fd
    lease.id, lease.uniqueid, lease._last_ok = '1', 'nonce', time.monotonic()
    lease._write_record({'id': '1', 'uniqueid': 'nonce'})
    monkeypatch.setattr(lease, '_delete', lambda *args, **kwargs: (_ for _ in ()).throw(httpx.ConnectError('synthetic')))
    try:
        with pytest.raises(httpx.ConnectError):
            lease.release()
        assert lease._lock_fd is None
        assert lease.record.exists()
    finally:
        lease._unlock()


def test_refused_duplicate_execute_keeps_active_keys(tmp_path, monkeypatch):
    stage = setup_executor(tmp_path, monkeypatch)
    owner = c.Ownership(c.ROOT, NEW)
    owner.acquire()
    try:
        with pytest.raises((BlockingIOError, c.CoordinatorRefused)):
            c.execute(NEW, ['tests/compiler/test_goldens.py'])
        assert (stage / 'web.key').exists() and (stage / 'canary.key').exists()
    finally:
        owner.close()
