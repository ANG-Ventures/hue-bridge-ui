"""Recovery/liveness controls for the expanded coordinator acceptance."""
import fcntl
import os

import pytest

from tests.harness import coordinator as c
from tests.compiler.test_coordinator_acceptance import OLD, NEW


def test_dead_observer_fences_next_admission(tmp_path, monkeypatch):
    owner = c.Ownership(tmp_path, OLD)
    owner.acquire()
    directory = tmp_path / OLD
    (directory / 'attached').touch()
    monkeypatch.setattr(c, 'require_owner', lambda *args: directory)
    try:
        with pytest.raises(c.CoordinatorRefused, match='disconnected'):
            with c.admitted('192.0.2.201', c.BRIDGE):
                pytest.fail('dead observer still permits writes')
        assert (directory / 'disconnected').exists()
        assert not list(directory.glob('pending-*.json'))
    finally:
        owner.close()


def test_legacy_exclusion_retained_until_owner_closes(tmp_path):
    owner = c.Ownership(tmp_path / 'coord', NEW)
    legacy = tmp_path / 'legacy'
    owner.exclude_legacy(legacy)
    fd = os.open(legacy / 'rig.lock', os.O_RDWR)
    try:
        with pytest.raises(BlockingIOError):
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        owner.close()
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    finally:
        os.close(fd)
        owner.close()


def test_unknown_recovery_kind_never_adopted(tmp_path):
    owner = c.Ownership(tmp_path, OLD)
    owner.acquire()
    owner.close()
    c.save(tmp_path / 'active.json', {'run': OLD, 'recovery_kind': 'e2e'})
    with pytest.raises(c.CoordinatorRefused, match='unsupported recovery kind'):
        c.Ownership(tmp_path, NEW).adopt(OLD)
    assert not (tmp_path / NEW).exists() and c.adopted_by(tmp_path, OLD) is None
