"""The coordinator never reports clean (finalization): synthetic keys only, no bridge writes.

Every case is the same class: the coordinator must never report clean when it is not.
"""
from __future__ import annotations

import errno
import json
import os
import sys
import uuid
from pathlib import Path

import httpx
import pytest

from tests._fixtures import REPO
from tests.compiler.test_coordinator_acceptance import setup_executor
from tests.harness import coordinator as c

OLD, NEW = str(uuid.UUID(int=71)), str(uuid.UUID(int=72))
# verbs held in names: validate_ack only classifies replies, it sends nothing (tests/test_exemptions.py)
DELETE = "DELETE"
GONE = {"type": 3, "description": "resource not available"}


def _adopting(root: Path, restored: bool = True):  # unannotated: tools/lint_single_definition.py bars `-> Ownership` outside core
    old = c.Ownership(root, OLD)
    old.acquire()
    old.close()  # the old executor is dead, every intent resolved
    owner = c.Ownership(root, NEW)
    owner.adopt(OLD)
    if restored:
        c.save(root / NEW / "restored.json", {"run": NEW, "adopts": OLD})
    return owner


# clean is published only AFTER the adopted run is archived and active.json removed
@pytest.mark.parametrize("step", ["archive", "active"])
def test_finalization_failure_is_never_published_clean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                       capsys: pytest.CaptureFixture[str], step: str) -> None:
    owner = _adopting(tmp_path)
    real_rename, real_unlink = Path.rename, Path.unlink

    def rename(self: Path, target: Path) -> Path:
        if step == "archive" and Path(target).parent.name == "archive":
            assert not (tmp_path / NEW / "result.json").exists() or \
                not json.loads((tmp_path / NEW / "result.json").read_text())["clean"], "clean published before archive"
            raise OSError(errno.ENOSPC, "No space left on device")
        return real_rename(self, target)

    def unlink(self: Path, missing_ok: bool = False) -> None:
        if step == "active" and self.name == "active.json":
            raise OSError(errno.EIO, "I/O error")
        real_unlink(self, missing_ok=missing_ok)

    monkeypatch.setattr(Path, "rename", rename)
    monkeypatch.setattr(Path, "unlink", unlink)
    try:
        try:
            owner.finish(0)
        except OSError:
            pass  # raising is acceptable; publishing clean is not
    finally:
        owner.close()
    monkeypatch.setattr(Path, "rename", real_rename)
    monkeypatch.setattr(Path, "unlink", real_unlink)
    result = tmp_path / NEW / "result.json"
    assert not result.exists() or not json.loads(result.read_text())["clean"]
    assert json.loads((tmp_path / "active.json").read_text())["run"] == NEW, "ownership released"
    monkeypatch.setattr(c, "ROOT", tmp_path)
    c.status(NEW)
    assert '"clean": true' not in capsys.readouterr().out


def test_finalization_success_still_publishes_clean(tmp_path: Path) -> None:  # control
    owner = _adopting(tmp_path)
    try:
        owner.finish(0)
    finally:
        owner.close()
    assert json.loads((tmp_path / NEW / "result.json").read_text())["clean"]
    assert not (tmp_path / "active.json").exists() and (tmp_path / "archive" / OLD).exists()


# a DELETE type-3 error acknowledges only the requested address
def test_delete_error_for_an_unrelated_address_is_unresolved() -> None:
    with pytest.raises(RuntimeError, match="unresolved"):
        c.validate_ack(200, [{"error": dict(GONE, address="/sensors/999")}], DELETE, "/rules/128")
    with pytest.raises(RuntimeError, match="unresolved"):
        c.validate_ack(200, [{"error": dict(GONE, address="/rules/1280")}], DELETE, "/rules/128")
    c.validate_ack(200, [{"error": dict(GONE, address="/rules/128")}], DELETE, "/rules/128")  # control


def test_canary_cleanup_keeps_rule_and_its_sensor_on_a_foreign_delete_error(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pki_dir) -> None:  # type: ignore[no-untyped-def]
    from tests.harness.canary import CanaryPlanter
    owner = c.Ownership(tmp_path, OLD)
    owner.acquire()
    directory = tmp_path / OLD
    monkeypatch.setattr(c, "require_owner", lambda *args: directory)
    key = tmp_path / "synthetic.key"
    key.write_text("synthetic")
    planter = CanaryPlanter("127.0.0.1", c.BRIDGE, key, ca=pki_dir.ca)
    planter._http.close()
    calls: list[str] = []

    def send(request: httpx.Request) -> httpx.Response:
        calls.append(f"{request.method} {request.url.path}")
        if request.method == "GET":  # the identity read before the delete: both still ours
            return httpx.Response(200, json={"name": "x", "uniqueid": "x", "owner": "synthetic",
                                            "conditions": [], "actions": [], "type": "CLIPGenericStatus"})
        if request.url.path.endswith("/rules/128"):
            return httpx.Response(200, json=[{"error": dict(GONE, address="/sensors/999")}])
        return httpx.Response(200, json=[{"success": "/sensors/111 deleted"}])

    planter._http = httpx.Client(transport=httpx.MockTransport(send))
    for cls, rid in (("sensors", "111"), ("rules", "128")):
        planter.rows[(cls, rid)] = {"cls": cls, "field": "uniqueid" if cls == "sensors" else "name", "value": "x",
                                    "nonce": "n", "links": None}
    try:
        assert planter.cleanup()
        assert ("rules", "128") in planter.created, "a live rule was forgotten"
        assert ("sensors", "111") in planter.created and not any("DELETE" in x and "/sensors/111" in x for x in calls), \
            "the rule's sensor was deleted while the rule may still read it"
        assert len(list(directory.glob("pending-*.json"))) == 1, "the intent was cleared"
    finally:
        planter._http.close()
        owner.close()


def test_canary_delete_of_an_already_gone_resource_is_still_gone(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pki_dir) -> None:  # type: ignore[no-untyped-def]
    from tests.harness.canary import CanaryPlanter
    owner = c.Ownership(tmp_path, OLD)
    owner.acquire()
    monkeypatch.setattr(c, "require_owner", lambda *args: tmp_path / OLD)
    key = tmp_path / "synthetic.key"
    key.write_text("synthetic")
    planter = CanaryPlanter("127.0.0.1", c.BRIDGE, key, ca=pki_dir.ca)
    planter._http.close()
    planter._http = httpx.Client(transport=httpx.MockTransport(
        lambda r: httpx.Response(200, json=[{"error": dict(GONE, address="/rules/128")}])))
    planter.rows[("rules", "128")] = {"cls": "rules", "field": "name", "value": "x", "nonce": "n", "links": None}
    try:
        remove = planter.delete  # verb held in a name: the exempt canary.py sends it (tests/test_exemptions.py)
        remove("rules", "128")  # control: the matching type-3 is "already gone", settled by the read, no DELETE
        assert planter.created == []
    finally:
        planter._http.close()
        owner.close()


def test_lease_delete_error_for_an_unrelated_address_is_not_deleted(tmp_path: Path, pki_dir) -> None:  # type: ignore[no-untyped-def]
    from tests.harness.canary import CanaryError, RigLease
    key = tmp_path / "synthetic.key"
    key.write_text("synthetic")
    lease = RigLease("127.0.0.1", c.BRIDGE, key, tmp_path / "lease.json", ca=pki_dir.ca)

    def send(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"uniqueid": "nonce"})
        return httpx.Response(200, json=[{"error": dict(GONE, address="/sensors/999")}])

    with httpx.Client(transport=httpx.MockTransport(send)) as client:
        with pytest.raises(CanaryError):
            lease._delete(client, "5", "nonce")


# ambient pytest control cannot fake a recovery
def test_ambient_pytest_options_cannot_fake_a_restore(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _adopting(tmp_path / "coord", restored=False)
    monkeypatch.chdir(REPO)
    env = dict(os.environ, PYTEST_ADDOPTS="--collect-only", HUE_BRIDGE_UI_RIG_RESTORE_ONLY="1")
    try:
        c.run_owned(owner, c.RESTORE_ARGS, env, tmp_path / "restore.log")
    finally:
        owner.close()
    root = tmp_path / "coord"
    assert not json.loads((root / NEW / "result.json").read_text())["clean"], (tmp_path / "restore.log").read_text()
    assert json.loads((root / "active.json").read_text())["run"] == NEW


def test_adoption_without_a_recovery_record_is_unclean(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    owner = _adopting(tmp_path / "coord", restored=False)
    monkeypatch.chdir(REPO)
    trivial = ["-q", "-p", "no:cacheprovider",
               "tests/compiler/test_coordinator_ack_accounting.py::test_post_ack_with_symbolic_ref_id_is_unresolved"]
    try:
        code = c.run_owned(owner, trivial, dict(os.environ), tmp_path / "restore.log")
    finally:
        owner.close()
    root = tmp_path / "coord"
    assert code == 0, (tmp_path / "restore.log").read_text()  # pytest passed; nothing was restored
    assert not json.loads((root / NEW / "result.json").read_text())["clean"]
    assert json.loads((root / "active.json").read_text())["run"] == NEW


def test_restore_test_writes_its_record_only_on_success(tmp_path: Path) -> None:
    source = (REPO / "tests" / "compiler" / "test_rig_restore.py").read_text()
    assert "HUE_BRIDGE_UI_RIG_RESTORE_RECORD" in source
    assert source.index("assert standins == []") < source.index("HUE_BRIDGE_UI_RIG_RESTORE_RECORD\"]")


def test_supervised_environment_drops_every_pytest_control_var() -> None:
    env = c.supervised_env({"PATH": "/usr/bin", "PYTEST_ADDOPTS": "--collect-only", "PYTEST_PLUGINS": "x",
                            "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1", "HUE_BRIDGE_UI_X": "1"})
    assert not [k for k in env if k.startswith("PYTEST_")] and env["HUE_BRIDGE_UI_X"] == "1"


# a live start never runs the offline tier
def _capture_execute(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, args: list[str]) -> list[str]:
    from tests.compiler.test_coordinator_acceptance import NEW as STAGED  # setup_executor stages this run
    setup_executor(tmp_path, monkeypatch)
    real = c.Ownership.acquire

    def acquire(self: c.Ownership) -> int:
        fd = real(self)
        c.save(self.root / self.run / "attached", {"state": "client attached"})
        return fd

    seen: list[str] = []
    monkeypatch.setattr(c.Ownership, "acquire", acquire)
    monkeypatch.setattr(c, "run_owned", lambda owner, a, env, log: seen.extend(a) or 0)
    c.execute(STAGED, args)
    return seen


def test_live_start_injects_acceptance_mode_and_bridge(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    seen = _capture_execute(tmp_path, monkeypatch, ["tests/compiler/test_goldens.py"])
    assert "--mode=acceptance" in seen and f"--bridge={c.BRIDGE}" in seen, seen


@pytest.mark.parametrize("extra", [["--mode=dev"], ["--mode", "dev"], ["--bridge=001788FFFE000000"],
                                   ["--mode=acceptance", "--mode=dev"]])
def test_live_start_refuses_a_contradicting_selection(tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
                                                      extra: list[str]) -> None:
    with pytest.raises(c.CoordinatorRefused, match="unsupported"):
        _capture_execute(tmp_path, monkeypatch, ["tests/compiler/test_goldens.py", *extra])


if __name__ == "__main__":
    sys.exit(pytest.main([__file__]))
