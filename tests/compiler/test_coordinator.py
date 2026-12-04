"""Deterministic coordinator safety checks; no bridge writes or live keys."""
from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from tests.harness import coordinator as c
from tests.compiler.harness import load_goldens

LIVE_COMPLETE = {"run": "aaa", "tier": "live", "goldens": 31, "passed": 31,
                 "golden_ids": [g["_file"].removesuffix(".json") for g in load_goldens()]}


def test_exclusive_acquire_and_completed_result(tmp_path: Path) -> None:
    a = c.Ownership(tmp_path, "aaa")
    a.acquire()
    try:
        with pytest.raises(BlockingIOError):
            c.Ownership(tmp_path, "bbb").acquire()
        c.save(tmp_path / "aaa" / c.COMPLETION_RECORD, LIVE_COMPLETE)  # the live suite's own record
        a.finish(0)
        assert json.loads((tmp_path / "aaa/result.json").read_text())["clean"]
    finally:
        a.close()
    b = c.Ownership(tmp_path, "bbb")
    b.acquire()
    b.finish(0)
    b.close()


def test_disconnect_does_not_release_an_admitted_executor(tmp_path: Path) -> None:
    # Closing the control pipe (SSH EOF) while the executor is blocked at its
    # admitted operation does not transfer ownership. Completion is explicit.
    source = """
import os,sys
from pathlib import Path
from tests.harness.coordinator import Ownership,save
from tests.compiler.harness import load_goldens
p=Path(sys.argv[1]); a=Ownership(p,'aaa'); a.acquire()
save(p/'aaa'/'pending-admitted.json',{'state':'admitted'})
print('admitted',flush=True)
sys.stdin.buffer.read()
print('disconnected',flush=True)
while not (p/'complete').exists():
    import time; time.sleep(.01)
(p/'aaa'/'pending-admitted.json').unlink()
save(p/'aaa'/'completed.json',{'run':'aaa','tier':'live','goldens':31,'passed':31,
    'golden_ids':[g['_file'].removesuffix('.json') for g in load_goldens()]})
a.finish(0); a.close()
"""
    proc = subprocess.Popen([sys.executable, "-u", "-c", source, str(tmp_path)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout is not None and proc.stdin is not None
        assert proc.stdout.readline().strip() == "admitted"
        proc.stdin.close()
        assert proc.stdout.readline().strip() == "disconnected"
        with pytest.raises(BlockingIOError):
            c.Ownership(tmp_path, "bbb").acquire()
        (tmp_path / "complete").touch()
        assert proc.wait(timeout=5) == 0
        assert json.loads((tmp_path / "aaa/result.json").read_text())["clean"]
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


def test_executor_kill_never_uses_pid_or_age_to_clear_intent(tmp_path: Path) -> None:
    source = """
import sys,time
from pathlib import Path
from tests.harness.coordinator import Ownership
x=Ownership(Path(sys.argv[1]),'aaa'); x.acquire(); print('owned',flush=True); time.sleep(120)
"""
    proc = subprocess.Popen([sys.executable, "-u", "-c", source, str(tmp_path)], stdout=subprocess.PIPE, text=True)
    try:
        assert proc.stdout is not None and proc.stdout.readline().strip() == "owned"
        proc.kill()
        proc.wait(timeout=5)
        with pytest.raises(c.CoordinatorRefused, match="previous executor unresolved"):
            c.Ownership(tmp_path, "bbb").acquire()
        assert json.loads((tmp_path / "active.json").read_text())["run"] == "aaa"
    finally:
        if proc.poll() is None:
            proc.kill()
        proc.wait(timeout=5)


def test_disconnected_zero_exit_keeps_ownership_until_operator_recovery(tmp_path: Path) -> None:
    owner = c.Ownership(tmp_path, "aaa")
    owner.acquire()
    c.disconnect(tmp_path / "aaa")
    owner.finish(0)
    owner.close()
    assert (tmp_path / "active.json").exists()
    assert not json.loads((tmp_path / "aaa/result.json").read_text())["clean"]


def test_ambiguous_post_prevents_even_successful_exit_reclamation(tmp_path: Path) -> None:
    owner = c.Ownership(tmp_path, "aaa")
    owner.acquire()
    c.save(tmp_path / "aaa/pending-op.json", {"state": "admitted"})
    owner.finish(0)
    owner.close()
    assert not json.loads((tmp_path / "aaa/result.json").read_text())["clean"]
    with pytest.raises(c.CoordinatorRefused, match="unresolved"):
        c.Ownership(tmp_path, "bbb").acquire()


def _owned(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[c.Ownership, Path]:
    owner = c.Ownership(tmp_path, "aaa")
    owner.acquire()
    monkeypatch.setattr(c, "require_owner", lambda host, bridge: tmp_path / "aaa")
    return owner, tmp_path / "aaa"


def test_admission_retains_intent_on_transport_timeout_and_fences_next_write(tmp_path: Path,
                                                                          monkeypatch: pytest.MonkeyPatch) -> None:
    owner, d = _owned(tmp_path, monkeypatch)
    with pytest.raises(TimeoutError):
        with c.admitted("192.0.2.201", c.BRIDGE):
            raise TimeoutError("response not observed")
    with pytest.raises(c.CoordinatorRefused, match="dependencies retained"):
        with c.admitted("192.0.2.201", c.BRIDGE):
            pytest.fail("a second write was admitted")
    assert len(list(d.glob("pending-*.json"))) == 1
    owner.close()


def test_disconnect_during_admitted_operation_fences_next_without_cancelling_it(tmp_path: Path,
                                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    owner, d = _owned(tmp_path, monkeypatch)
    with c.admitted("192.0.2.201", c.BRIDGE):
        assert len(list(d.glob("pending-*.json"))) == 1
        c.disconnect(d)
        # The admitted transport still runs. Only its actual completion clears
        # pending; the disconnect fence itself cannot clear or cancel it.
        assert len(list(d.glob("pending-*.json"))) == 1
    assert not list(d.glob("pending-*.json"))
    with pytest.raises(c.CoordinatorRefused, match="disconnected"):
        with c.admitted("192.0.2.201", c.BRIDGE):
            pytest.fail("new write after disconnect")
    owner.close()


def test_live_lease_sensor_never_created_reaped_or_released_outside_coordinator(tmp_path: Path) -> None:
    from tests.harness.canary import RigLease
    for host in ("192.0.2.201", "192.0.2.202"):
        with pytest.raises(c.CoordinatorRefused, match="leases are retired"):
            RigLease(host, c.BRIDGE, tmp_path / "no-key", tmp_path / "lease.json")
    assert not list(tmp_path.iterdir())


def test_live_mutators_refuse_without_coordinator_before_reading_keys(tmp_path: Path,
                                                                      monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("HUE_BRIDGE_UI_COORDINATOR_FD", raising=False)
    monkeypatch.delenv("HUE_BRIDGE_UI_COORDINATOR_RUN", raising=False)
    from tests.harness.canary import CanaryPlanter
    with pytest.raises(c.CoordinatorRefused, match="coordinator executor"):
        CanaryPlanter("192.0.2.201", c.BRIDGE, tmp_path / "missing-key")
    with pytest.raises(c.CoordinatorRefused, match="only for Middle"):
        CanaryPlanter("192.0.2.202", "another-bridge", tmp_path / "missing-key")


def test_finalization_closes_admission_for_a_writer_that_already_passed_require_owner(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A helper passes require_owner(), pytest exits 0 and finish(0) runs, then
    the helper journals. It must be refused, and finish must not leave a takeover-able state."""
    owner = c.Ownership(tmp_path, "aaa")
    owner.acquire()

    def passed_then_finished(host: str, bridge: str) -> Path:
        owner.finish(0)  # pytest exits while the helper is between require_owner and the gate
        return tmp_path / "aaa"
    monkeypatch.setattr(c, "require_owner", passed_then_finished)
    with pytest.raises(c.CoordinatorRefused, match="admission closed"):
        with c.admitted("192.0.2.201", c.BRIDGE):
            pytest.fail("a write was admitted after finalization")
    assert not list((tmp_path / "aaa").glob("pending-*.json"))
    owner.close()


@pytest.mark.skipif(not Path("/proc/self/fdinfo").exists(), reason="flock holder proof needs Linux /proc")
def test_require_owner_refuses_an_independent_open_of_the_owner_lock(tmp_path: Path,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """An independent open of owner.lock plus the run id must not authorize."""
    monkeypatch.setattr(c, "ROOT", tmp_path)
    monkeypatch.setattr(c.socket, "gethostname", lambda: c.EXECUTOR.hostname.lower())
    monkeypatch.setattr(c.Path, "home", classmethod(lambda cls: Path(c.EXECUTOR.home)))
    owner = c.Ownership(tmp_path, "aaa")
    real = owner.acquire()
    rogue = os.open(tmp_path / "owner.lock", os.O_RDWR)
    try:
        monkeypatch.setenv("HUE_BRIDGE_UI_COORDINATOR_RUN", "aaa")
        monkeypatch.setenv("HUE_BRIDGE_UI_COORDINATOR_FD", str(rogue))
        with pytest.raises(c.CoordinatorRefused):
            c.require_owner("192.0.2.201", c.BRIDGE)
        monkeypatch.setenv("HUE_BRIDGE_UI_COORDINATOR_FD", str(real))
        assert c.require_owner("192.0.2.201", c.BRIDGE) == tmp_path / "aaa"
    finally:
        os.close(rogue)
        owner.close()


def test_legacy_rig_state_with_restore_obligations_refuses_startup(tmp_path: Path) -> None:
    """An armed light pre-state in the pre-coordinator dir blocks the first run."""
    (tmp_path / "rig.lock").write_text("")
    (tmp_path / "archive").mkdir()
    c.legacy_unresolved(tmp_path)  # lock + archive only: settled
    c.legacy_unresolved(tmp_path / "absent")
    (tmp_path / "light-8.json").write_text('{"on": false}')
    with pytest.raises(c.CoordinatorRefused, match="light-8.json"):
        c.legacy_unresolved(tmp_path)


def _replies(replies: dict[tuple[str, str], object], calls: list[tuple[str, str]]) -> object:
    """Stand-in transport (httpx MockTransport): fixed reply per (method, path); records calls."""
    import httpx

    def handle(request: httpx.Request) -> httpx.Response:
        path = request.url.path.split("/api/", 1)[1].split("/", 1)[1]
        calls.append((request.method, path))
        return httpx.Response(200, json=replies.get((request.method, path), [{"success": "/" + path + " deleted"}]))
    return httpx.Client(transport=httpx.MockTransport(handle))


def _owned_planter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pki_dir: object, items: list[tuple[str, str]],
                   replies: dict[tuple[str, str], object], calls: list[tuple[str, str]]) -> tuple[Any, Any]:
    """A planter owning `items` (rows as `create` records them, key `synthetic`), over a transport whose GET of each
    item answers the body `is_ours()` wants, so a delete reaches the DELETE; `replies` override per (method, path)."""
    from tests.harness.canary import CanaryPlanter, id_field
    owner, _ = _owned(tmp_path, monkeypatch)
    (tmp_path / "k").write_text("synthetic")
    p = CanaryPlanter("127.0.0.1", c.BRIDGE, tmp_path / "k", ca=pki_dir.ca)  # type: ignore[attr-defined]
    for cls, rid in items:
        p.rows[(cls, rid)] = {"cls": cls, "field": id_field(cls), "value": f"x-{rid}", "nonce": "0badc0de",
                              "links": [] if cls == "resourcelinks" else None}
        shape = {"sensors": {"type": "CLIPGenericStatus"}, "rules": {"conditions": [], "actions": []},
                 "schedules": {"command": {}}, "scenes": {"lights": []}, "groups": {"lights": []}}
        replies.setdefault(("GET", f"{cls}/{rid}"),
                           {**shape.get(cls, {}), id_field(cls): f"x-{rid}", "owner": "synthetic", "links": []})
    p._http = _replies(replies, calls)  # type: ignore[assignment]
    return owner, p


def _deletes(calls: list[tuple[str, str]]) -> list[tuple[str, str]]:
    return [x for x in calls if x[0] == "DELETE"]


@pytest.mark.parametrize("reply", [[], [{}]])
def test_unacknowledged_rule_delete_keeps_intent_rule_and_dependent_sensor(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pki_dir: object, reply: object) -> None:
    """HTTP 200 `[]`/`[{}]` is not a deletion."""
    from tests.harness.canary import CanaryError, CanaryPlanter
    calls: list[tuple[str, str]] = []
    owner, p = _owned_planter(tmp_path, monkeypatch, pki_dir, [("sensors", "111"), ("rules", "128")],
                              {("DELETE", "rules/128"): reply}, calls)
    errors = p.cleanup()
    assert errors and p.created == [("sensors", "111"), ("rules", "128")]
    assert _deletes(calls) == [("DELETE", "rules/128")]
    assert len(list((tmp_path / "aaa").glob("pending-*.json"))) == 1
    with pytest.raises(CanaryError):
        CanaryPlanter._ack(p, __import__("httpx").Response(200, json=[{"success": {}}]), "create", create=True)
    owner.close()


_REFUSED = [{"error": {"type": 1, "address": "/schedules/5", "description": "unauthorized user"}}]


def test_refused_schedule_delete_keeps_its_clock_sensor(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pki_dir: object) -> None:
    """A refused schedule DELETE keeps the clock sensor its command writes, as a
    leftover, never deleted; `created` (and so the ledger's obligation) still holds both."""
    calls: list[tuple[str, str]] = []
    owner, p = _owned_planter(tmp_path, monkeypatch, pki_dir, [("sensors", "111"), ("schedules", "5")],
                              {("DELETE", "schedules/5"): _REFUSED}, calls)
    errors = p.cleanup()
    assert _deletes(calls) == [("DELETE", "schedules/5")]
    assert p.created == [("sensors", "111"), ("schedules", "5")]
    assert any("kept /sensors/111" in e for e in errors)
    owner.close()


def test_probe_made_close_keeps_the_clock_sensor_after_a_refused_schedule_delete(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pki_dir: object) -> None:
    """The probe side: `Made.close()` is the planter's cleanup over the probe's items, so a
    failed schedule drop keeps its sensor, and an item the planter still owns stays in `made.items`."""
    from tests.e2e import test_p4_probes as p4
    calls: list[tuple[str, str]] = []
    owner, p = _owned_planter(tmp_path, monkeypatch, pki_dir,
                              [("sensors", "111"), ("schedules", "5"), ("resourcelinks", "3"), ("rules", "9")],
                              {("DELETE", "schedules/5"): _REFUSED}, calls)
    made = p4.Made(p)
    made.items = [("sensors", "111"), ("schedules", "5"), ("resourcelinks", "3")]  # rule 9 is another probe's
    with pytest.raises(AssertionError, match="kept /sensors/111"):
        made.close()
    assert _deletes(calls) == [("DELETE", "schedules/5")], "the link is kept too (a cascade path), rule 9 untouched"
    assert made.items == [("sensors", "111"), ("schedules", "5"), ("resourcelinks", "3")]
    assert ("rules", "9") in p.created
    owner.close()


_RULE_REFUSED = [{"error": {"type": 1, "address": "/rules/128", "description": "unauthorized user"}}]


def test_refused_rule_delete_keeps_the_schedule_and_sensor_it_references(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pki_dir: object) -> None:
    """A rule can target a schedule, so a refused rule DELETE keeps schedules AND sensors."""
    calls: list[tuple[str, str]] = []
    owner, p = _owned_planter(tmp_path, monkeypatch, pki_dir, [("sensors", "111"), ("schedules", "5"), ("rules", "128")],
                              {("DELETE", "rules/128"): _RULE_REFUSED}, calls)
    errors = p.cleanup()
    assert _deletes(calls) == [("DELETE", "rules/128")]
    assert p.created == [("sensors", "111"), ("schedules", "5"), ("rules", "128")]
    assert any("kept /schedules/5: a rule" in e for e in errors) and any("kept /sensors/111" in e for e in errors)
    owner.close()


def test_refused_schedule_delete_still_deletes_a_rule_it_cannot_reference(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pki_dir: object) -> None:
    """The other direction: a schedule's command never names a rule, so the rule still goes; the sensor stays. Rules go
    before schedules whatever their creation order."""
    calls: list[tuple[str, str]] = []
    owner, p = _owned_planter(tmp_path, monkeypatch, pki_dir, [("sensors", "111"), ("rules", "128"), ("schedules", "5")],
                              {("DELETE", "schedules/5"): _REFUSED}, calls)
    errors = p.cleanup()
    assert _deletes(calls) == [("DELETE", "rules/128"), ("DELETE", "schedules/5")]
    assert p.created == [("sensors", "111"), ("schedules", "5")]
    assert any("kept /sensors/111: a schedule" in e for e in errors)
    owner.close()


def test_probe_made_close_keeps_schedule_and_sensor_after_a_refused_rule_delete(
        tmp_path: Path, monkeypatch: pytest.MonkeyPatch, pki_dir: object) -> None:
    """The probe side: a failed rule drop keeps every schedule, sensor and link."""
    from tests.e2e import test_p4_probes as p4
    calls: list[tuple[str, str]] = []
    owner, p = _owned_planter(tmp_path, monkeypatch, pki_dir,
                              [("sensors", "111"), ("schedules", "5"), ("rules", "128"), ("resourcelinks", "3")],
                              {("DELETE", "rules/128"): _RULE_REFUSED}, calls)
    made = p4.Made(p)
    made.items = list(p.created)
    with pytest.raises(AssertionError, match="a rule delete failed"):  # pytest elides the long list
        made.close()
    assert _deletes(calls) == [("DELETE", "rules/128")]
    assert set(made.items) == {("sensors", "111"), ("schedules", "5"), ("rules", "128"), ("resourcelinks", "3")}
    owner.close()


def test_probe_schedule_due_and_baseline_are_read_per_schedule_before_its_post(
        monkeypatch: pytest.MonkeyPatch) -> None:
    """A slow install batch never leaves a schedule due before it exists. Each schedule's
    due time is computed from the bridge clock read right before ITS POST, and its clock baseline is read first."""
    from datetime import datetime, timedelta

    from tests.e2e import test_p4_probes as p4
    monkeypatch.setattr(p4, "PACE_S", 0)
    clock = [datetime(2026, 11, 2, 12, 0, 0)]
    order: list[str] = []

    class Br:
        def get(self, path: str) -> object:
            order.append(f"GET {path}")
            if path == "config":
                return {"UTC": clock[0].strftime(p4.LT)}
            return {"state": {"lastupdated": "none"}}

        def local_now(self) -> datetime:
            return clock[0]

    class Stub:
        def create(self, cls: str, body: dict[str, object]) -> str:
            order.append(f"POST {body['description']}")
            clock[0] += timedelta(seconds=p4.LEAD_S + 60)  # every POST outlasts LEAD_S (W-form retries)
            return str(len(order))

        def read(self, cls: str, rid: str) -> dict[str, object]:  # the per-schedule readback
            order.append(f"READ {cls}/{rid}")
            return {}

    monkeypatch.setattr(p4, "CRESULTS", {"p4_created": []})
    inst = p4.Installed()
    made = p4.Made(Stub())  # type: ignore[arg-type]
    for k in ("f2", "f1", "f4", "f5_0", "f5_1"):
        before = clock[0]
        inst.install(Br(), made, k, "9")  # type: ignore[arg-type]
        assert inst.due[k] >= before + timedelta(seconds=p4.LEAD_S), (k, inst.due[k], before)
    assert inst.due["f5_1"] - inst.due["f5_0"] > timedelta(seconds=p4.F5_STAGGER_S)
    assert inst.forms["f2"] == inst.due["f2"].strftime(p4.LT)
    # the clock sensor's baseline is read BEFORE that schedule's POST, never after the whole batch
    for k in ("f2", "f1"):
        assert order.index("GET sensors/9") < order.index(f"POST hue_bridge_ui p4 {k}")
    assert [i for i, x in enumerate(order) if x == "GET sensors/9"][1] > order.index("POST hue_bridge_ui p4 f2")


def test_probe_poller_watches_each_schedule_from_its_own_post(monkeypatch: pytest.MonkeyPatch) -> None:
    """F4 fires every 60 s from its POST, so the poller runs while the batch installs and traces
    a schedule from the first poll after its own POST, never only after the whole batch."""
    from tests.e2e import test_p4_probes as p4
    monkeypatch.setattr(p4, "PACE_S", 0)
    monkeypatch.setattr(p4, "CRESULTS", {"p4_created": []})
    full: dict[str, Any] = {"config": {"UTC": "2026-11-02T20:00:00"}, "sensors": {"9": {"state": {"lastupdated": "none"}}},
                            "schedules": {}}

    class Br:
        def full(self) -> dict[str, Any]:
            return full

        def get(self, path: str) -> Any:
            return {"UTC": full["config"]["UTC"]} if path == "config" else full["sensors"]["9"]

        def local_now(self) -> Any:
            return p4._parse(full["config"]["UTC"])

    class Stub:
        def create(self, cls: str, body: dict[str, Any]) -> str:
            rid = str(len(full["schedules"]) + 1)
            full["schedules"][rid] = {"status": "enabled", "localtime": body["localtime"], "starttime": "x"}
            return rid

        def read(self, cls: str, rid: str) -> dict[str, Any]:
            return dict(full[cls][rid])

    inst = p4.Installed()
    made = p4.Made(Stub())  # type: ignore[arg-type]
    poll = p4.Poller(Br(), {"f4": "9", "f2": "9"}, inst.schedules)  # type: ignore[arg-type]
    poll.poll()
    assert poll.trace == {}, "nothing to trace before any POST"
    inst.install(Br(), made, "f4", "9")  # type: ignore[arg-type]
    poll.poll()  # the poll the thread runs between two installs: F4 is already watched
    full["sensors"]["9"]["state"]["lastupdated"] = "2026-11-02T20:01:00"  # F4's first fire, mid-batch
    poll.poll()
    inst.install(Br(), made, "f2", "9")  # type: ignore[arg-type]
    poll.poll()
    assert [t["present"] for t in poll.trace["f4"]] == [True] and len(poll.trace["f2"]) == 1
    assert poll.fires["f4"] == ["2026-11-02T20:01:00"], "the mid-batch fire was seen as it happened"


def test_probe_gone_sends_no_delete_for_a_cascaded_resource(monkeypatch: pytest.MonkeyPatch) -> None:
    """A resource the bridge already removed is forgotten ledger-only, never DELETEd."""
    from tests.e2e import test_p4_probes as p4
    calls: list[tuple[str, str]] = []

    class Stub:
        def remove(self, cls: str, rid: str) -> None:
            calls.append(("remove", f"/{cls}/{rid}"))

        def forget(self, cls: str, rid: str) -> None:
            calls.append(("forget", f"/{cls}/{rid}"))

    made = p4.Made(Stub())  # type: ignore[arg-type]
    made.items = [("scenes", "abc")]
    made.gone("scenes", "abc")
    assert calls == [("forget", "/scenes/abc")] and made.items == []


# ---- the bridge probe suite: its own selection, its own completion record --------------------

PROBES = "tests/e2e/test_p4_probes.py"


def _probe_record(**over: object) -> dict[str, object]:
    from tests.e2e.rig import P4_PROBES
    return {"run": "aaa", "tier": "live", "suite": "p4_probes", "probes": sorted(P4_PROBES),
            "passed": sorted(P4_PROBES), **over}


def test_probe_file_alone_is_its_own_suite() -> None:
    assert c.validate_selection([PROBES, "--proxy", "--mode=acceptance", f"--bridge={c.BRIDGE}"]).name == "p4_probes"
    assert c.validate_selection(["tests/compiler/test_goldens.py"]).name == "goldens"


@pytest.mark.parametrize("args", [[PROBES, "tests/compiler/test_goldens.py"], [PROBES, PROBES], [PROBES, "-k", "cap"],
                                  [PROBES + "::test_resourcelink_cap"], ["tests/e2e/test_phase2.py"]])
def test_probe_file_mixed_or_subset_is_refused(args: list[str]) -> None:
    with pytest.raises(c.CoordinatorRefused, match="unsupported"):
        c.validate_selection(args)


@pytest.mark.parametrize("suite,record,clean", [
    ("p4_probes", None, True),
    ("p4_probes", {"passed": []}, False),
    ("p4_probes", {"probes": ["f2_oneshot"], "passed": ["f2_oneshot"]}, False),
    ("p4_probes", {"tier": "offline"}, False),
    ("p4_probes", {"suite": "goldens"}, False),
    ("p4_probes", "goldens-record", False),  # a goldens record never clears a probe start
    ("goldens", None, False),  # nor a probe record a goldens start
])
def test_probe_completion_record_gates_clean(tmp_path: Path, suite: str, record: object, clean: bool) -> None:
    owner = c.Ownership(tmp_path, "aaa", selection=suite)
    owner.acquire()
    body = LIVE_COMPLETE if record == "goldens-record" else _probe_record(**(record or {}))  # type: ignore[arg-type]
    c.save(tmp_path / "aaa" / c.COMPLETION_RECORD, body)
    try:
        owner.finish(0)
    finally:
        owner.close()
    assert json.loads((tmp_path / "aaa" / "result.json").read_text())["clean"] is clean


@pytest.mark.parametrize("host,ok", [("rig-executor", True), ("RIG-EXECUTOR", True), ("OTHER-BOX", False), ("ci", False)])
def test_executor_hosts_are_a_fixed_allowlist(monkeypatch: pytest.MonkeyPatch, host: str, ok: bool) -> None:
    monkeypatch.setenv("HUE_BRIDGE_UI_RIG_HOST", "ci")  # the client's env never widens the allowlist
    monkeypatch.setattr(c.socket, "gethostname", lambda: host)
    monkeypatch.setattr(c.Path, "home", classmethod(lambda cls: Path(c.EXECUTOR.home)))
    assert c.executor_host() is ok
