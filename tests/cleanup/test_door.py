"""The foreign-delete door on the writable fake bridge (the Middle baseline re-keyed raw):
dry run, ticked decoys deleted, Middle's 6 real zombies listed and never ticked, abort, partial, lost
response settled by readback, principal / fence / digest / list / cap refusals, and the one-door guards."""

from __future__ import annotations

import ast
import json
import shutil
import subprocess
import sys
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.bridge.client import BridgeError
from hue_bridge_ui.cleanup import DELETE_FENCE, WRITE_FENCE, Door, Fences, StoredList, row_key
from hue_bridge_ui.core.cleanup import Predicate, digest
from hue_bridge_ui.core.receipts import OpKind, OpOutcome
from hue_bridge_ui.writer.errors import Code, WriteRefused
from tests._fixtures import REPO
from tests.writer.conftest import WRig, foreign_owner_raw
from tests.writer.conftest import wrig as wrig  # noqa: F401 - the writable fake bridge fixture, used by name

B = "EC5EEDFFFEAF55DC"
NAME = "Middle Bridge"
REAL_ZOMBIES = {"rules/9", "rules/10", "rules/68", "rules/69", "rules/77", "rules/78"}  # the Middle baseline's 6


def test_foreign_delete_restore_session_is_graded_by_its_restore_not_the_e2e_gate(monkeypatch: pytest.MonkeyPatch) -> None:
    from types import SimpleNamespace
    from tests.e2e import conftest as e2e
    session = SimpleNamespace(items=[SimpleNamespace(fspath="tests/e2e/test_p4c_rig_restore.py")],
                              config=SimpleNamespace(getoption=lambda *a: "acceptance"), exitstatus=0)
    monkeypatch.setenv("HUE_BRIDGE_UI_RIG_RESTORE_ONLY", "1")
    monkeypatch.setitem(e2e.RESULTS, "tier", "live")
    e2e.pytest_sessionfinish(session, 0)
    assert session.exitstatus == 0


@pytest.mark.parametrize("cls,payload", [
    ("schedules", {"command": {"body": {"state": {"status": 1}}}}),
    ("rules", {"actions": [{"body": {"state": {"status": 1}, "battery": 1}}]}),
    ("rules", {"conditions": [{"state": {"status": 1}}]}),
    ("scenes", {"lightstates": {"1": {"state": {"status": 1}}}}),
])
def test_recovery_preserves_stored_payloads(cls: str, payload: dict[str, Any]) -> None:
    import copy
    from tests.harness.p4c_recovery import CLASSES, normalise
    before: dict[str, Any] = {c: {} for c in CLASSES}
    before[cls]["1"] = payload
    after = copy.deepcopy(before)
    # Every stored payload literal must remain part of the recovery proof.
    def change(value: Any) -> None:
        if isinstance(value, dict):
            for k, v in value.items():
                if k == "status":
                    value[k] = 2
                else:
                    change(v)
        elif isinstance(value, list):
            for v in value:
                change(v)
    change(after)
    assert normalise(before) != normalise(after)


def test_recovery_ignores_only_live_telemetry() -> None:
    import copy
    from tests.harness.p4c_recovery import CLASSES, normalise
    before: dict[str, Any] = {c: {} for c in CLASSES}
    before["sensors"]["1"] = {"state": {"status": 1}, "config": {"battery": 90, "on": True}}
    after = copy.deepcopy(before)
    after["sensors"]["1"]["state"]["status"] = 2
    after["sensors"]["1"]["config"]["battery"] = 89
    assert normalise(before) == normalise(after)
    after["sensors"]["1"]["config"]["on"] = False
    assert normalise(before) != normalise(after)


@pytest.mark.parametrize("version", [None, 1, 2])
def test_recovery_refuses_legacy_prestate_before_cleanup(tmp_path: Path, version: int | None) -> None:
    from types import SimpleNamespace
    from tests.harness.p4c_recovery import CLASSES, restore_p4c
    old, current = tmp_path / "old", tmp_path / "new"
    old.mkdir()
    prestate: dict[str, Any] = {c: {} for c in CLASSES}
    if version is not None:
        prestate["normaliser_version"] = version
    (old / "bridge-before.json").write_text(json.dumps(prestate))
    with pytest.raises(RuntimeError, match="unproven:legacy_prestate"):
        restore_p4c(old, current, "new", SimpleNamespace(),
                    SimpleNamespace(full=lambda: pytest.fail("legacy baseline reached bridge")))
    assert not current.exists()


@pytest.mark.parametrize("drift", ["activation", "lightstates"])
def test_recovery_refuses_configuration_drift(tmp_path: Path, drift: str) -> None:
    import copy
    from types import SimpleNamespace
    from tests.harness.p4c_recovery import CLASSES, normalise, restore_p4c
    old, current = tmp_path / "old", tmp_path / "new"
    (old / "e2e").mkdir(parents=True)
    current.mkdir()
    ledger = old / "e2e" / "p4c-canary.jsonl"
    ledger.touch()
    full: dict[str, Any] = {c: {} for c in CLASSES}
    full["schedules"]["1"] = {"status": "enabled"}
    full["scenes"]["1"] = {"name": "stored"}
    stored = {"1": {"on": True, "bri": 100}}
    before = copy.deepcopy(full)
    before["scenes"]["1"]["lightstates"] = copy.deepcopy(stored)
    if drift == "activation":
        full["scenes"] = {}
        before["scenes"] = {}
    (old / "bridge-before.json").write_text(json.dumps(normalise(before)))
    reader = SimpleNamespace(full=lambda: copy.deepcopy(full), tokenise=lambda x: x,
                             schedule_generations=lambda x, _: x,
                             get_class=lambda _: {"lightstates": stored})
    planter = SimpleNamespace(_ledger=ledger, adopt=lambda: None, cleanup=lambda: [])
    if drift == "lightstates":
        restore_p4c(old, current, "new", planter, reader)
        (current / "restored.json").unlink()
    if drift == "activation":
        full["schedules"]["1"]["status"] = "disabled"
    else:
        stored["1"]["bri"] = 101
    with pytest.raises(RuntimeError, match="snapshot differs"):
        restore_p4c(old, current, "new", planter, reader)
    assert not (current / "restored.json").exists()


def _sched_snapshot(**schedule: Any) -> dict[str, Any]:
    from tests.harness.p4c_recovery import CLASSES
    full: dict[str, Any] = {c: {} for c in CLASSES}
    full["schedules"]["1"] = {"name": "x_G87_2", "time": "PT00:00:06", "autodelete": False, "status": "disabled",
                              "command": {"address": "/api/k/groups/0/action", "method": "PUT",
                                          "body": {"on": False}}, **schedule}
    full["rules"]["126"] = {"status": "enabled", "conditions": [],
                            "actions": [{"address": "/schedules/1", "method": "PUT", "body": {"status": "enabled"}}]}
    return full


def test_recovery_rule_driven_schedule_status_is_volatile_and_audited() -> None:
    import copy
    from tests.harness.p4c_recovery import normalise
    before = _sched_snapshot()
    after = copy.deepcopy(before)
    after["schedules"]["1"]["status"] = "enabled"
    assert normalise(before) == normalise(after)
    assert normalise(before)["volatile_schedule_status"] == ["1"]
    # Everything else about a rule-driven schedule stays compared.
    for field, value in (("command", {"address": "/api/k/groups/0/action", "method": "PUT", "body": {"on": True}}),
                         ("time", "PT00:00:07"), ("name", "other"), ("owner", "key:other")):
        changed = copy.deepcopy(before)
        changed["schedules"]["1"][field] = value
        assert normalise(before) != normalise(changed), field


@pytest.mark.parametrize("case", ["clock_form", "no_rule", "disabled_rule", "other_target", "non_status_body"])
def test_recovery_non_rule_driven_schedule_status_still_refuses(case: str) -> None:
    import copy
    from tests.harness.p4c_recovery import normalise
    before = _sched_snapshot(**({"localtime": "W127/T07:00:00"} if case == "clock_form" else {}))
    action = before["rules"]["126"]["actions"][0]
    if case == "no_rule":
        del before["rules"]["126"]
    elif case == "disabled_rule":
        before["rules"]["126"]["status"] = "disabled"
    elif case == "other_target":
        action["address"] = "/schedules/2"
    elif case == "non_status_body":
        action["body"] = {"localtime": "W127/T07:00:00"}
    after = copy.deepcopy(before)
    after["schedules"]["1"]["status"] = "enabled"
    assert normalise(before)["volatile_schedule_status"] == []
    assert normalise(before) != normalise(after)


def test_recovery_invalidates_stale_restore_record_before_retry(tmp_path: Path) -> None:
    """A failed retry must not leave an earlier success certificate."""
    import copy
    from types import SimpleNamespace
    from tests.harness.p4c_recovery import normalise, restore_p4c
    old, current = tmp_path / "old", tmp_path / "new"
    (old / "e2e").mkdir(parents=True)
    current.mkdir()
    ledger = old / "e2e" / "p4c-canary.jsonl"
    ledger.touch()
    full = _sched_snapshot(localtime="W127/T07:00:00")
    (old / "bridge-before.json").write_text(json.dumps(normalise(full)))
    reader = SimpleNamespace(full=lambda: copy.deepcopy(full), tokenise=lambda x: x,
                             schedule_generations=lambda x, _: x, get_class=lambda _: {"lightstates": {}})
    planter = SimpleNamespace(_ledger=ledger, adopt=lambda: None, cleanup=lambda: [])
    restore_p4c(old, current, "new", planter, reader)
    assert (current / "restored.json").exists()
    full["schedules"]["1"]["status"] = "enabled"
    with pytest.raises(RuntimeError, match="snapshot differs"):
        restore_p4c(old, current, "new", planter, reader)
    assert not (current / "restored.json").exists()


def test_foreign_delete_adoption_never_runs_the_planting_drill(monkeypatch: pytest.MonkeyPatch) -> None:
    """A recovery-only (adoption) run selects exactly the restore node and the drill skips under it."""
    import importlib
    from tests.harness import coordinator as c
    nodes = [a for a in c.P4C_RESTORE_ARGS if a.startswith("tests/")]
    assert nodes == ["tests/e2e/test_p4c_rig_restore.py::test_p4c_restore"]
    monkeypatch.setenv("HUE_BRIDGE_UI_RIG_RESTORE_ONLY", "1")
    import tests.e2e.test_p4c_rig_restore as m
    m = importlib.reload(m)
    try:
        skips = [mk for mk in getattr(m.test_recovery_roundtrip, "pytestmark", []) if mk.name == "skipif"]
        assert skips and all(mk.args[0] is True for mk in skips)
    finally:
        monkeypatch.delenv("HUE_BRIDGE_UI_RIG_RESTORE_ONLY")
        importlib.reload(m)


def test_foreign_delete_adoption_restores_old_ledger_and_requires_readback(wrig: WRig, tmp_path: Path,
                                                              monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.harness import coordinator as c
    from tests.harness.canary import CanaryPlanter
    old, new = "00000000-0000-0000-0000-000000000001", "00000000-0000-0000-0000-000000000002"
    root = tmp_path / "coord"
    owner = c.Ownership(root, old, "p4c_foreign_delete")
    owner.acquire()
    directory = root / old / "e2e"
    directory.mkdir()
    from tests.harness.p4c_recovery import normalise
    from tests.harness.snapshot import snapshot
    baseline = normalise(snapshot(wrig.w.reader))
    (root / old / "bridge-before.json").write_text(json.dumps(baseline))
    journal = directory / "journal" / "j.jsonl"
    journal.parent.mkdir()
    journal.touch()
    ledger = directory / "p4c-canary.jsonl"
    cp = CanaryPlanter("127.0.0.1", B, wrig.keyfile, ca=wrig.pki.ca, port=wrig.port, ledger=ledger)
    try:
        sid = cp.create("sensors", {"name": "recovery", "type": "CLIPGenericStatus", "modelid": "x",
                                  "manufacturername": "x", "swversion": "1", "uniqueid": "recovery",
                                  "recycle": False, "state": {"status": 0}, "config": {"on": True}})
        rid = cp.create("rules", {"name": "recovery", "status": "disabled", "recycle": False,
                                "conditions": [{"address": f"/sensors/{sid}/state/status", "operator": "dx"}],
                                "actions": [{"address": "/groups/0/action", "method": "PUT", "body": {"on": True}}]})
        lid = cp.create("resourcelinks", {"name": "recovery", "classid": 10011, "type": "Link",
                                        "description": "recovery", "recycle": False,
                                        "links": [f"/rules/{rid}", f"/sensors/{sid}"]})
        owner.close()
        adopted = c.Ownership(root, new)
        adopted.adopt(old)
        try:
            from tests.harness.p4c_recovery import restore_p4c
            # A deleted ledger entry is not proof: the final fresh bridge read must expose this leftover.
            real_cleanup = cp.cleanup
            monkeypatch.setattr(cp, "cleanup", lambda: [])
            with pytest.raises(RuntimeError, match="canary.*readback"):
                restore_p4c(root / old, root / new, new, cp, wrig.w.reader)
            assert not (root / new / c.RESTORE_RECORD).exists()
            monkeypatch.setattr(cp, "cleanup", real_cleanup)
            journal.unlink()  # no writer intent ever appended: legitimate pre-write abort
            restore_p4c(root / old, root / new, new, cp, wrig.w.reader)
            assert all(i not in wrig.fb.dump[cls] for cls, i in
                       (("sensors", sid), ("rules", rid), ("resourcelinks", lid)))
            assert adopted.restored(root / new)
            (root / new / c.RESTORE_RECORD).unlink()
            baseline["schedules"]["990"] = {"command": {"body": {"state": {"status": 1}}}}
            wrig.fb.dump["schedules"]["990"] = {"command": {"body": {"state": {"status": 2}}}}
            (root / old / "bridge-before.json").write_text(json.dumps(baseline))
            with pytest.raises(RuntimeError, match="snapshot differs"):
                restore_p4c(root / old, root / new, new, cp, wrig.w.reader)
            assert not adopted.restored(root / new)
            del baseline["schedules"]["990"]
            del wrig.fb.dump["schedules"]["990"]
            baseline["sensors"]["1"]["name"] = "unexpected structural change"
            (root / old / "bridge-before.json").write_text(json.dumps(baseline))
            with pytest.raises(RuntimeError, match="snapshot differs"):
                restore_p4c(root / old, root / new, new, cp, wrig.w.reader)
            assert not adopted.restored(root / new)
            assert "tests/e2e/test_p4c_rig_restore.py::test_p4c_restore" in c.P4C_RESTORE_ARGS
        finally:
            adopted.close()
    finally:
        owner.close()
        cp.cleanup()
        cp._http.close()


class Env:
    def __init__(self, **kw: str) -> None:
        self.e: dict[str, str] = {DELETE_FENCE: B, WRITE_FENCE: B, **kw}

    def __call__(self) -> Mapping[str, str]:
        return self.e


def _plant(wrig: WRig) -> dict[str, str]:
    """Decoys (3 zombie rules on deleted sensors, 2 orphan sensors) and traps, all foreign (the iConnectHue
    owner), written straight into the fake: the planter's job on the live bridge (canary key)."""
    fb, owner = wrig.fb, foreign_owner_raw(wrig.fb)
    s, r, sc, rl = fb.dump["sensors"], fb.dump["rules"], fb.dump["schedules"], fb.dump["resourcelinks"]

    def sensor(sid: str, t: str = "CLIPGenericStatus") -> None:
        s[sid] = {"type": t, "name": f"decoy {sid}", "modelid": "x", "manufacturername": "x", "swversion": "1",
                  "uniqueid": f"decoy-{sid}", "recycle": False, "state": {"status": 0, "lastupdated": "none"},
                  "config": {"on": True, "reachable": True}}

    def rule(rid: str, conds: list[str], acts: list[str] = (), status: str = "resourcedeleted",  # type: ignore[assignment]
             recycle: bool = False) -> None:
        r[rid] = {"name": f"decoy {rid}", "owner": owner, "created": "2026-11-03T00:00:00", "lasttriggered": "none",
                  "timestriggered": 0, "status": status, "recycle": recycle,
                  "conditions": [{"address": a, "operator": "dx"} for a in conds],
                  "actions": [{"address": a, "method": "PUT", "body": {"status": 1}} for a in acts]}

    for sid in ("901", "902", "903", "904", "905"):
        sensor(sid)
    sensor("906", "CLIPSwitch")
    for rid, gone in (("901", "991"), ("902", "992"), ("903", "993")):
        rule(rid, [f"/sensors/{gone}/state/lastupdated"])                                    # decoy zombies
    rule("904", ["/sensors/994/state/lastupdated"])                                          # trap: linked
    rule("905", ["/sensors/995/state/lastupdated"], recycle=True)                            # trap: recycle
    rule("906", ["/sensors/903/state/status"], status="enabled")                             # 903: condition-only
    rule("907", ["/sensors/1/state/lastupdated"], ["/sensors/904/state"], status="enabled")  # 904: action-only
    rule("908", ["/sensors/1/state/lastupdated"], ["/groups/0/action"], status="disabled")   # disabled, healthy
    r["908"]["actions"][0]["body"] = {"on": True}
    sc["901"] = {"name": "decoy", "localtime": "W127/T03:00:00", "status": "enabled",
                 "command": {"address": f"/api/{owner}/sensors/905/state", "method": "PUT", "body": {"status": 1}}}
    rl["901"] = {"name": "decoy bundle", "owner": owner, "classid": 10011, "type": "Link", "recycle": False,
                 "description": "x", "links": ["/rules/904"]}
    return {"zombies": "rules/901 rules/902 rules/903", "orphans": "sensors/901 sensors/902"}


DECOYS = ["rules/901", "rules/902", "rules/903", "sensors/901", "sensors/902"]


@pytest.fixture
def door(wrig: WRig, tmp_path: Path) -> Iterator[tuple[Door, Env]]:
    _plant(wrig)
    env = Env()
    yield Door({B: wrig.w}, lambda b: NAME, tmp_path / "lists", fences=Fences(env)), env


def _go(d: Door, lst: StoredList, keys: list[str], principal: str = "ace") -> Any:
    rows = d.select(lst, keys)
    dg = digest(rows)
    return d.execute(lst.list_id, keys, dg, f"{NAME} {dg[:8]}", principal)


def test_dry_run_lists_decoys_and_real_zombies_and_no_trap(door: tuple[Door, Env]) -> None:
    d, _ = door
    lst = d.dry_run(B, "apollo")
    keys = {row_key(r): r for r in lst.rows}
    assert set(keys) == set(DECOYS) | REAL_ZOMBIES
    assert {k for k, r in keys.items() if r.predicate is Predicate.orphan_virtual} == {"sensors/901", "sensors/902"}
    assert not keys["sensors/901"].default and keys["rules/901"].default
    assert d.load(lst.list_id) == lst and lst.principal == "apollo"
    stored = json.loads((d._store / f"{lst.list_id}.json").read_text())  # server-stored
    assert len(stored["rows"]) == 11


def test_ticked_decoys_deleted_real_zombies_untouched(door: tuple[Door, Env], wrig: WRig) -> None:
    d, _ = door
    lst = d.dry_run(B, "ace")
    rc = _go(d, lst, DECOYS)
    assert rc.source_snapshot["state"] == "complete" and len(rc.ops) == 5
    assert all(o.kind is OpKind.delete and o.outcome is OpOutcome.ok and o.pre_image for o in rc.ops)
    assert rc.source_snapshot["dry_run_principal"] == "ace" and rc.principal == "ace"
    deletes = sorted(p for m, p, _, _ in wrig.fb.writes if m == "DELETE")
    assert deletes == sorted("/" + k for k in DECOYS)
    for k in REAL_ZOMBIES:
        cls, rid = k.split("/")
        assert rid in wrig.fb.dump[cls]
    # rules before the sensors they read: the batch order
    assert [o.addr.cls.value for o in rc.ops] == ["rules"] * 3 + ["sensors"] * 2
    # one-way: revert refuses a receipt holding deletes
    with pytest.raises(WriteRefused) as e:
        wrig.w.revert(rc.receipt_id, principal="ace")
    assert e.value.reason == "receipt_contains_delete"
    # the next dry run lists only the real zombies
    assert {row_key(r) for r in d.dry_run(B, "ace").rows} == REAL_ZOMBIES


def test_a_decoy_mutated_after_dry_run_aborts_with_zero_deletes(door: tuple[Door, Env], wrig: WRig) -> None:
    d, _ = door
    lst = d.dry_run(B, "ace")
    wrig.fb.dump["rules"]["902"]["name"] = "renamed by its app"
    with pytest.raises(WriteRefused) as e:
        _go(d, lst, DECOYS)
    assert e.value.code is Code.DIVERGED and e.value.reason == "recheck_fingerprint"
    assert not [w for w in wrig.fb.writes if w[0] == "DELETE"]
    aborted = [r for r in (wrig.w.store.get(x) for x, _, _ in wrig.w.store.all_rows()) if r is not None]
    assert [r.source_snapshot["state"] for r in aborted] == ["aborted"] and aborted[0].ops == ()


def test_a_rejected_delete_stops_the_batch_partial(door: tuple[Door, Env], wrig: WRig) -> None:
    d, _ = door
    lst = d.dry_run(B, "ace")
    keys = ["rules/901", "rules/902", "rules/903", "sensors/901"]
    seen: list[str] = []

    def drop_third(method: str, path: str, body: Any) -> Any:
        if method == "DELETE":
            seen.append(path)
            if len(seen) == 3:
                return [{"error": {"type": 901, "address": path, "description": "internal error"}}]
        return None
    wrig.fb.reject_next = drop_third
    rc = _go(d, lst, keys)
    assert rc.source_snapshot["state"] == "partial(2/4)"
    assert [o.outcome for o in rc.ops] == [OpOutcome.ok, OpOutcome.ok, OpOutcome.unknown]
    wrig.fb.reject_next = None
    left = {row_key(r) for r in d.dry_run(B, "ace").rows}
    assert {"rules/903", "sensors/901"} <= left and not {"rules/901", "rules/902"} & left


def test_a_lost_response_is_settled_by_readback(door: tuple[Door, Env], wrig: WRig,
                                                monkeypatch: pytest.MonkeyPatch) -> None:
    d, _ = door
    lst = d.dry_run(B, "ace")
    real = wrig.w._session.send

    def lose(method: str, path: str, body: Any = None) -> Any:
        real(method, path, body)
        raise BridgeError(f"{B}: ReadTimeout on {method} {path}")
    monkeypatch.setattr(wrig.w._session, "send", lose)
    rc = _go(d, lst, ["rules/901"])
    assert rc.source_snapshot["state"] == "complete" and rc.ops[0].outcome is OpOutcome.ok


def test_principal_apollo_is_refused(door: tuple[Door, Env], wrig: WRig) -> None:
    d, _ = door
    lst = d.dry_run(B, "apollo")
    with pytest.raises(WriteRefused) as e:
        _go(d, lst, DECOYS, principal="apollo")
    assert e.value.code is Code.OWNERSHIP and e.value.reason == "foreign_delete_principal"
    assert "owner only" in e.value.detail  # the door's own check, before anything else is looked at
    assert not [w for w in wrig.fb.writes if w[0] == "DELETE"]


def test_owner_is_hue_bridge_ui_owner(door: tuple[Door, Env], wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The owner-only check reads `HUE_BRIDGE_UI_OWNER`, not the name `ace`. With another owner, `ace` is
    refused by the door AND the writer, and the owner's execute deletes; the receipt records the principal."""
    d, _ = door
    monkeypatch.setenv("HUE_BRIDGE_UI_OWNER", "alice")
    monkeypatch.setenv("HUE_BRIDGE_UI_PRINCIPALS", "alice,ace")
    lst = d.dry_run(B, "ace")
    with pytest.raises(WriteRefused) as e:
        _go(d, lst, DECOYS, principal="ace")
    assert e.value.reason == "foreign_delete_principal" and "owner only" in e.value.detail
    rows = d.select(lst, DECOYS)
    with pytest.raises(WriteRefused) as e:
        exec("w.foreign_delete('b', rows, principal='ace', fence=lambda: None, meta={})",
             {"__name__": "hue_bridge_ui.cleanup.planted", "w": wrig.w, "rows": rows})
    assert e.value.reason == "foreign_delete_principal" and e.value.detail == "ace"
    assert not [w for w in wrig.fb.writes if w[0] == "DELETE"]
    rc = _go(d, lst, DECOYS, principal="alice")
    assert rc.source_snapshot["state"] == "complete" and rc.principal == "alice"
    assert sorted(p for m, p, _, _ in wrig.fb.writes if m == "DELETE") == sorted("/" + k for k in DECOYS)


def test_writer_refuses_apollo_too(door: tuple[Door, Env], wrig: WRig) -> None:
    """Layer 2: the writer's own principal check, called as if from inside the door package (its caller
    guard admits `hue_bridge_ui.cleanup.*`), so the door's check is not in the way."""
    d, _ = door
    lst = d.dry_run(B, "ace")
    rows = d.select(lst, DECOYS)
    with pytest.raises(WriteRefused) as e:
        exec("w.foreign_delete('b', rows, principal='apollo', fence=lambda: None, meta={})",
             {"__name__": "hue_bridge_ui.cleanup.planted", "w": wrig.w, "rows": rows})
    assert e.value.reason == "foreign_delete_principal" and e.value.detail == "apollo"
    assert not [w for w in wrig.fb.writes if w[0] == "DELETE"]


@pytest.mark.parametrize("env,why", [({DELETE_FENCE: ""}, "foreign_delete_fence"),
                                     ({WRITE_FENCE: ""}, "bridge_not_writable"),
                                     ({DELETE_FENCE: "EC5EEDFFFE1475F8"}, "foreign_delete_fence"),
                                     ({WRITE_FENCE: "EC5EEDFFFE1475F8"}, "bridge_not_writable")])
def test_one_fence_without_the_other_refuses(door: tuple[Door, Env], wrig: WRig, env: dict[str, str],
                                             why: str) -> None:
    d, e = door
    lst = d.dry_run(B, "ace")
    e.e.update(env)
    with pytest.raises(WriteRefused) as x:
        _go(d, lst, DECOYS)
    assert x.value.reason == why
    assert not [w for w in wrig.fb.writes if w[0] == "DELETE"]


def test_fence_is_reread_before_every_delete(door: tuple[Door, Env], wrig: WRig) -> None:
    d, e = door
    lst = d.dry_run(B, "ace")
    n = 0

    def pull(method: str, path: str, body: Any) -> Any:
        nonlocal n
        if method == "DELETE":
            n += 1
            if n == 1:
                e.e[DELETE_FENCE] = ""  # the kill switch, flipped mid-batch
        return None
    wrig.fb.reject_next = pull
    rc = _go(d, lst, ["rules/901", "rules/902"])
    assert rc.source_snapshot["state"] == "partial(1/2)" and "foreign_delete_fence" in rc.source_snapshot["stopped"]


def test_fence_revoked_during_the_fresh_read_stops_that_delete(door: tuple[Door, Env], wrig: WRig,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """The item-level read is bridge I/O; a fence cleared while it is in flight
    must still stop that item's DELETE."""
    d, e = door
    lst = d.dry_run(B, "ace")
    real, calls = wrig.w._snapshot, 0

    def snap() -> Any:
        nonlocal calls
        calls += 1
        out = real()
        if calls == 2:  # 1 = batch-level read, 2 = item 0's fresh read
            e.e[DELETE_FENCE] = ""
        return out
    monkeypatch.setattr(wrig.w, "_snapshot", snap)
    rc = _go(d, lst, ["rules/901"])
    assert rc.source_snapshot["state"] == "partial(0/1)" and "foreign_delete_fence" in rc.source_snapshot["stopped"]
    assert not [w for w in wrig.fb.writes if w[0] == "DELETE"]


def test_the_door_feeds_kept_records_to_dry_run_and_both_rechecks(door: tuple[Door, Env], wrig: WRig,
                                                                  tmp_path: Path,
                                                                  monkeypatch: pytest.MonkeyPatch) -> None:
    """A retired adopted resource reaches the list only through the door's `kept` source, and
    execution rechecks against the SAME source (an empty set there would refuse the row as `predicate`)."""
    from hue_bridge_ui.core.address import Address, Class
    from hue_bridge_ui.core.ownership import Ownership
    bundle = Address(Class.resourcelinks, "901")
    wrig.fb.dump["resourcelinks"]["901"]["links"] = []  # unlinked: rule 904 is no longer named by it
    real = wrig.w._owner_of

    def owner_of(view: Any) -> Any:
        own = real(view)
        return lambda r: Ownership.adopted if r.address == bundle else own(r)
    monkeypatch.setattr(wrig.w, "_owner_of", owner_of)
    seen: list[str] = []

    def kept(bid: str) -> frozenset[Address]:
        seen.append(bid)
        return frozenset({bundle})
    assert not [r for r in door[0].dry_run(B, "ace").rows if r.address == bundle]  # no kept source: not listed
    d = Door({B: wrig.w}, lambda b: NAME, tmp_path / "k", fences=Fences(Env()), kept=kept)
    lst = d.dry_run(B, "ace")
    row = next(r for r in lst.rows if r.address == bundle)
    assert row.predicate is Predicate.retired_adopted
    rc = _go(d, lst, ["resourcelinks/901"])
    assert rc.source_snapshot["state"] == "complete" and seen == [B, B, B]  # dry run, batch recheck, item recheck
    assert [p for m, p, _, _ in wrig.fb.writes if m == "DELETE"] == ["/resourcelinks/901"]


def test_a_record_that_leaves_kept_mid_batch_is_refused_at_the_item_recheck(door: tuple[Door, Env], wrig: WRig,
                                                                           tmp_path: Path,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """`kept` is a provider, read after each fresh snapshot. An adopted bundle whose import
    record leaves `kept` between the batch-level read and its own item read is refused (`retired_adopted` no
    longer holds): receipt partial(0/1), nothing DELETEd."""
    from hue_bridge_ui.core.address import Address, Class
    from hue_bridge_ui.core.ownership import Ownership
    bundle = Address(Class.resourcelinks, "901")
    wrig.fb.dump["resourcelinks"]["901"]["links"] = []
    real = wrig.w._owner_of

    def owner_of(view: Any) -> Any:
        own = real(view)
        return lambda r: Ownership.adopted if r.address == bundle else own(r)
    monkeypatch.setattr(wrig.w, "_owner_of", owner_of)
    records = {bundle}
    d = Door({B: wrig.w}, lambda b: NAME, tmp_path / "k", fences=Fences(Env()), kept=lambda b: frozenset(records))
    lst = d.dry_run(B, "ace")
    assert [r.predicate for r in lst.rows if r.address == bundle] == [Predicate.retired_adopted]
    calls, snap0 = 0, wrig.w._snapshot

    def snap() -> Any:
        nonlocal calls
        calls += 1
        out = snap0()
        if calls == 2:  # 1 = batch-level read, 2 = item 0's fresh read: the record is released meanwhile
            records.clear()
        return out
    monkeypatch.setattr(wrig.w, "_snapshot", snap)
    rc = _go(d, lst, ["resourcelinks/901"])
    assert rc.source_snapshot["state"] == "partial(0/1)", rc.source_snapshot
    assert not [w for w in wrig.fb.writes if w[0] == "DELETE"]


def test_item_recheck_refuses_a_new_reference_from_a_pending_schedule(
        door: tuple[Door, Env], wrig: WRig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from hue_bridge_ui.core.address import Address, Class
    from hue_bridge_ui.core.ownership import Ownership
    targets = {Address(Class.schedules, "910"), Address(Class.schedules, "911")}
    owner = foreign_owner_raw(wrig.fb)
    for sid in ("910", "911"):
        wrig.fb.dump["schedules"][sid] = {
            "name": sid, "status": "disabled", "localtime": "W127/T03:00:00",
            "command": {"address": f"/api/{owner}/groups/0/action", "method": "PUT", "body": {"on": True}}}
    real = wrig.w._owner_of

    def owner_of(view: Any) -> Any:
        own = real(view)
        return lambda r: Ownership.adopted if r.address in targets else own(r)
    monkeypatch.setattr(wrig.w, "_owner_of", owner_of)
    d = Door({B: wrig.w}, lambda b: NAME, tmp_path / "schedule", fences=Fences(Env()),
             kept=lambda b: frozenset(targets))
    lst = d.dry_run(B, "ace")
    snap0, calls = wrig.w._snapshot, 0

    def snap() -> Any:
        nonlocal calls
        calls += 1
        if calls == 2:
            wrig.fb.dump["schedules"]["911"]["command"] = {
                "address": f"/api/{owner}/schedules/910", "method": "PUT", "body": {"status": "enabled"}}
        return snap0()
    monkeypatch.setattr(wrig.w, "_snapshot", snap)
    rc = _go(d, lst, ["schedules/910", "schedules/911"])
    assert rc.source_snapshot["state"] == "partial(0/2)"
    assert not [w for w in wrig.fb.writes if w[0] == "DELETE"]


def test_executed_batch_cannot_delete_a_recreated_sensor(door: tuple[Door, Env], wrig: WRig) -> None:
    import copy
    d, _ = door
    lst = d.dry_run(B, "ace")
    pre = copy.deepcopy(wrig.fb.dump["sensors"]["901"])
    _go(d, lst, ["sensors/901"])
    wrig.fb.dump["sensors"]["901"] = pre
    with pytest.raises(WriteRefused, match="batch_already_executed"):
        _go(d, lst, ["sensors/901"])
    assert wrig.fb.dump["sensors"]["901"] == pre


def test_consumed_rows_cannot_be_replayed_with_a_different_selection(door: tuple[Door, Env], wrig: WRig) -> None:
    import copy
    d, _ = door
    lst = d.dry_run(B, "ace")
    pre = copy.deepcopy(wrig.fb.dump["sensors"]["901"])
    _go(d, lst, ["sensors/901", "sensors/902"])
    wrig.fb.dump["sensors"]["901"] = pre
    with pytest.raises(WriteRefused, match="batch_already_executed"):
        _go(d, lst, ["sensors/901"])
    assert wrig.fb.dump["sensors"]["901"] == pre
    assert _go(d, lst, ["rules/901"]).source_snapshot["state"] == "complete"  # disjoint selection remains valid


def test_wal_completion_consumes_rows_when_projection_failed(
        door: tuple[Door, Env], wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    import copy
    from hue_bridge_ui.core.receipts import RecordKind
    d, _ = door
    lst = d.dry_run(B, "ace")
    pre = copy.deepcopy(wrig.fb.dump["sensors"]["901"])
    apply = wrig.w.store.apply

    def fail_once(rec: Any) -> None:
        if rec.kind is RecordKind.write_log:
            raise OSError("projection unavailable")
        apply(rec)
    with monkeypatch.context() as m:
        m.setattr(wrig.w.store, "apply", fail_once)
        with pytest.raises(OSError, match="projection unavailable"):
            _go(d, lst, ["sensors/901"])
    wrig.fb.dump["sensors"]["901"] = pre
    with pytest.raises(WriteRefused, match="batch_already_executed"):
        _go(d, lst, ["sensors/901"])
    assert wrig.fb.dump["sensors"]["901"] == pre


def test_fence_revoked_during_wal_flush_prevents_the_send(
        door: tuple[Door, Env], wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    from hue_bridge_ui.core.receipts import RecordKind
    d, env = door
    lst = d.dry_run(B, "ace")
    log = wrig.w._log

    def revoke(kind: Any, payload: Any) -> None:
        log(kind, payload)
        if kind is RecordKind.intent:
            env.e[DELETE_FENCE] = ""
    monkeypatch.setattr(wrig.w, "_log", revoke)
    rc = _go(d, lst, ["sensors/901"])
    assert rc.source_snapshot["state"] == "partial(0/1)"
    assert not [w for w in wrig.fb.writes if w[0] == "DELETE"]


@pytest.mark.parametrize("cascade", [True, False])
def test_cascade_victims_are_journaled_before_send_and_settled_by_readback(
        door: tuple[Door, Env], wrig: WRig, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, cascade: bool) -> None:
    from hue_bridge_ui.core.address import Address, Class
    from hue_bridge_ui.core.ownership import Ownership
    d, _ = door
    targets = {Address(Class.resourcelinks, "901"), Address(Class.sensors, "901"), Address(Class.sensors, "902")}
    wrig.fb.cascade_gc = cascade
    wrig.fb.dump["resourcelinks"]["901"]["links"] = ["/sensors/901", "/sensors/902"]
    for sid in ("901", "902"):
        wrig.fb.dump["sensors"][sid]["recycle"] = True
    real = wrig.w._owner_of

    def owner_of(view: Any) -> Any:
        own = real(view)
        return lambda r: Ownership.adopted if r.address in targets else own(r)
    monkeypatch.setattr(wrig.w, "_owner_of", owner_of)
    d = Door({B: wrig.w}, lambda b: NAME, tmp_path / "cascade", fences=Fences(Env()),
             kept=lambda b: frozenset(targets))
    lst = d.dry_run(B, "ace")
    seen: list[dict[str, Any]] = []

    def before_send(method: str, path: str, body: Any) -> None:
        if method == "DELETE":
            seen.extend(dict(r.payload) for r in wrig.w.journal.records() if r.kind.value == "intent")
    wrig.fb.reject_next = before_send
    rc = _go(d, lst, ["resourcelinks/901", "sensors/901", "sensors/902"])
    assert {p["path"] for p in seen} == {"/resourcelinks/901", "/sensors/901", "/sensors/902"}
    assert all(p["pre_image"] for p in seen)
    children = [p for p in seen if p.get("method") == "CASCADE"]
    assert len(children) == 2 and all(p["parent_op"] == 0 for p in children)
    assert len(rc.ops) == 3 and all(o.pre_image for o in rc.ops)
    assert rc.source_snapshot["state"] == ("complete" if cascade else "partial(1/3)")
    assert sum(o.outcome is OpOutcome.ok for o in rc.ops) == (3 if cascade else 1)
    assert [p for m, p, _, _ in wrig.fb.writes if m == "DELETE"] == ["/resourcelinks/901"]


def test_malformed_fence_fails_startup(wrig: WRig, tmp_path: Path) -> None:
    for bad in ("EC5EEDFFFEAF55D", "192.0.2.201", "ec5eedffffeaf55dcx"):
        with pytest.raises(ValueError):
            Door({B: wrig.w}, lambda b: NAME, tmp_path, fences=Fences(Env(**{DELETE_FENCE: bad})))


@pytest.mark.parametrize("fence", [DELETE_FENCE, WRITE_FENCE])
def test_a_lowercase_fence_id_is_the_same_bridge(wrig: WRig, tmp_path: Path, fence: str) -> None:
    """The fences normalise ids exactly like the writer allowlist (one parser,
    `hue_bridge_ui.core.bridges.bridge_ids`), so ` ec5eedfffeaf55dc ` is Middle, never a startup crash."""
    from hue_bridge_ui.core.bridges import bridge_ids
    from hue_bridge_ui.writer.allowlist import Allowlist
    assert bridge_ids(f" {B.lower()} ", "X") == frozenset({B})
    assert Allowlist.from_env({"HUE_BRIDGE_UI_WRITABLE_BRIDGES": f" {B.lower()} "}).writable == frozenset({B})
    f = Fences(Env(**{fence: f" {B.lower()} "}))
    d = Door({B: wrig.w}, lambda b: NAME, tmp_path, fences=f)
    f.check(B)          # accepted, not refused
    f.check(B.lower())  # either spelling of the id names the same bridge
    assert d.fences is f


def test_digest_list_confirmation_and_cap_refusals(door: tuple[Door, Env], wrig: WRig) -> None:
    d, _ = door
    lst = d.dry_run(B, "ace")
    rows = d.select(lst, DECOYS)
    dg = digest(rows)
    cases = [
        (lambda: d.execute(lst.list_id, DECOYS, "0" * 64, f"{NAME} {'0' * 8}", "ace"), "digest_mismatch"),
        (lambda: d.execute(lst.list_id, DECOYS, digest(rows[:4]), f"{NAME} {dg[:8]}", "ace"), "digest_mismatch"),
        (lambda: d.execute("fl_0123456789abcdef", DECOYS, dg, f"{NAME} {dg[:8]}", "ace"), "unknown_list"),
        (lambda: d.execute("../../etc/passwd", DECOYS, dg, f"{NAME} {dg[:8]}", "ace"), "unknown_list"),
        (lambda: d.execute(lst.list_id, DECOYS, dg, f"Front Bridge {dg[:8]}", "ace"), "typed_confirmation"),
        (lambda: d.execute(lst.list_id, DECOYS + ["rules/1"], dg, f"{NAME} {dg[:8]}", "ace"), "unknown_row"),
    ]
    for fn, why in cases:
        with pytest.raises(WriteRefused) as e:
            fn()
        assert e.value.reason == why, why
    assert not [w for w in wrig.fb.writes if w[0] == "DELETE"]


def test_more_than_30_rows_refused(wrig: WRig, tmp_path: Path) -> None:
    owner = foreign_owner_raw(wrig.fb)
    for i in range(31):
        wrig.fb.dump["rules"][str(800 + i)] = {"name": "z", "owner": owner, "status": "resourcedeleted",
                                               "recycle": False, "conditions": [
                                                   {"address": f"/sensors/{700 + i}/state/status", "operator": "dx"}],
                                               "actions": []}
    d = Door({B: wrig.w}, lambda b: NAME, tmp_path, fences=Fences(Env()))
    lst = d.dry_run(B, "ace")
    keys = [row_key(r) for r in lst.rows if r.id.startswith("8") and len(r.id) == 3]
    assert len(keys) == 31
    with pytest.raises(WriteRefused) as e:
        _go(d, lst, keys)
    assert e.value.reason == "batch_cap"
    assert not [w for w in wrig.fb.writes if w[0] == "DELETE"]


# ---------------------------------------------------------------- the one door

def test_writer_foreign_delete_refuses_any_caller_but_the_door(door: tuple[Door, Env], wrig: WRig) -> None:
    d, _ = door
    lst = d.dry_run(B, "ace")
    with pytest.raises(TypeError, match="hue_bridge_ui.cleanup door"):
        wrig.w.foreign_delete("b", list(lst.rows), principal="ace", fence=lambda: None, meta={})
    assert not [w for w in wrig.fb.writes if w[0] == "DELETE"]


def test_ordinary_execute_never_deletes_a_foreign_zombie(wrig: WRig) -> None:
    """`execute()` has no proof path: a plain delete of a foreign zombie is refused (foreign x delete)."""
    from hue_bridge_ui.core.address import Address, Class
    from hue_bridge_ui.writer.writer import Op, Plan
    with pytest.raises(WriteRefused) as e:
        wrig.w.execute(Plan(B, "x", (Op(OpKind.delete, Address(Class.rules, "9"), expect_tag=None),)),
                       principal="ace", confirm="delete /rules/9")
    assert e.value.code is Code.OWNERSHIP
    assert not [w for w in wrig.fb.writes if w[0] == "DELETE"]


LINT = Path(sys.executable).with_name("lint-imports")


@pytest.mark.skipif(not LINT.exists(), reason="import-linter not installed in this venv")
@pytest.mark.parametrize("module", ["control/planted.py", "web/programs_planted.py", "backend/planted.py"])
def test_planted_import_of_the_door_breaks_the_contract(tmp_path: Path, module: str) -> None:
    """The programmer (control, backend) and every other non-door package cannot reach `hue_bridge_ui.cleanup`."""
    pkg = tmp_path / "hue_bridge_ui"
    shutil.copytree(REPO / "hue_bridge_ui", pkg, ignore=shutil.ignore_patterns("__pycache__"))
    target = pkg / module
    if module == "web/programs_planted.py":  # the contract names hue_bridge_ui.web.programs: plant inside it
        target = pkg / "web" / "programs.py"
        target.write_text(target.read_text() + "\nfrom hue_bridge_ui.cleanup import Door  # planted\n")
    else:
        target.write_text("from hue_bridge_ui.cleanup import Door  # planted one-door violation\n")
    cfg = tmp_path / "pyproject.toml"
    cfg.write_text((REPO / "pyproject.toml").read_text())
    r = subprocess.run([str(LINT), "--config", str(cfg)], cwd=tmp_path, capture_output=True, text=True, timeout=120,
                       env={"PYTHONPATH": str(tmp_path), "PATH": "/usr/bin:/bin"})
    assert r.returncode != 0, r.stdout
    assert "only the foreign-delete door reaches hue_bridge_ui.cleanup" in r.stdout and "BROKEN" in r.stdout


def _imports(path: Path) -> set[str]:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    out: set[str] = set()
    for n in ast.walk(tree):
        if isinstance(n, ast.ImportFrom) and n.module:
            out.add(n.module)
        elif isinstance(n, ast.Import):
            out |= {a.name for a in n.names}
    return out


def test_inventory_cannot_reach_the_door_or_the_writer(tmp_path: Path) -> None:
    """`scripts/inventory.py` is not a package (import-linter cannot see it): its imports are checked here,
    and the same check goes red on a planted copy."""
    banned = ("hue_bridge_ui.cleanup", "hue_bridge_ui.writer")
    src = REPO / "scripts" / "inventory.py"
    assert not {m for m in _imports(src) if m.startswith(banned)}
    planted = tmp_path / "inventory.py"
    planted.write_text(src.read_text() + "\nfrom hue_bridge_ui.cleanup import Door  # planted\n")
    assert {m for m in _imports(planted) if m.startswith(banned)} == {"hue_bridge_ui.cleanup"}


# ---------------------------------------------------------------- live-test canary identity

def _canary_planter(wrig: WRig, keys: list[str]) -> Any:
    """A real `CanaryPlanter` (its `is_ours()` is the predicate under test) holding identity rows for `keys`, as if
    it had created them: the stamped field is the body's own (a sensor's `uniqueid`)."""
    from tests.harness.canary import CanaryPlanter, id_field
    kf = wrig.tmp / "canary.key"
    raw = foreign_owner_raw(wrig.fb)
    kf.write_text(raw + "\n")
    wrig.fb.extra_keys[raw] = "canary"  # the planter reads raw bodies with its own key (owner untokenised)
    cp = CanaryPlanter("127.0.0.1", B, kf, ca=wrig.pki.ca, port=wrig.port)
    for k in keys:
        cls, rid = k.split("/")
        f = id_field(cls)
        cp.rows[(cls, rid)] = {"cls": cls, "field": f, "value": wrig.fb.dump[cls][rid][f], "nonce": "n", "links": None}
    return cp


def _seen(wrig: WRig) -> dict[Any, Any]:
    from hue_bridge_ui.core.address import Class, Resource
    full = wrig.w.reader.full()
    return {(c, str(i)): Resource(c, str(i), b) for c in (Class.sensors, Class.rules, Class.resourcelinks)
            for i, b in (full.get(c.value) or {}).items()}


ORPHANS = ["sensors/901", "sensors/902"]


def test_live_canary_fixture_normalises_key_and_application_owner_aliases(
        door: tuple[Door, Env], wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Middle measurement: web GET owner=application id, canary GET owner=raw key."""
    from types import SimpleNamespace
    from hue_bridge_ui.bridge.client import ReadOnlyBridgeClient
    from tests.e2e.test_p4c_foreign_delete import planter as live_planter, verify_canary_batch

    d, _ = door
    cp = _canary_planter(wrig, DECOYS)
    app = "12345678-abcd-4321-abcd-123456789abc"
    other = ReadOnlyBridgeClient("127.0.0.1", B, wrig.keyfile, ca_path=wrig.pki.ca, port=wrig.port)
    raw_key = foreign_owner_raw(wrig.fb)
    for reader in (wrig.w.reader, other):
        get = reader._get
        def web_get(path: str, get: Any = get) -> Any:
            return json.loads(json.dumps(get(path)).replace(raw_key, app))
        monkeypatch.setattr(reader, "_get", web_get)
        monkeypatch.setattr(reader, "application_id", lambda raw: app)
    p2 = SimpleNamespace(tmp=wrig.tmp, ip="127.0.0.1", bridge_id=B, canary_key=wrig.tmp / "canary.key",
                         ca=wrig.pki.ca, port=wrig.port, w=wrig.w, proxy=SimpleNamespace(reader=other))
    fixture = live_planter.__wrapped__(p2)
    try:
        next(fixture)
        lst = d.dry_run(B, "ace")
        verify_canary_batch(cp, d.select(lst, DECOYS), _seen(wrig), wrig.w.reader.tokenise)
        assert wrig.w.reader.tokenise({"owner": raw_key}) == other.tokenise({"owner": app})
    finally:
        fixture.close()
        other.close()
        cp._http.close()


def test_live_guard_runs_a_batch_of_planter_resources(door: tuple[Door, Env], wrig: WRig) -> None:
    """Positive control over every decoy class (rules carry an `owner` Hue Bridge UI's reader tokenises:
    refused the planter's own rules when identity was judged on the view): planter rows pass and are deleted."""
    from tests.e2e.test_p4c_foreign_delete import verify_canary_batch
    d, _ = door
    cp = _canary_planter(wrig, DECOYS)
    lst = d.dry_run(B, "ace")
    verify_canary_batch(cp, d.select(lst, DECOYS), _seen(wrig), wrig.w.reader.tokenise)
    from tests.e2e.test_p4c_foreign_delete import _go as live_go
    assert live_go(d, lst, DECOYS, cp, _seen(wrig)).source_snapshot["state"] == "complete"
    assert sorted(p for m, p, _, _ in wrig.fb.writes if m == "DELETE") == sorted("/" + k for k in DECOYS)


def test_live_guard_refuses_a_non_canary_sensor_under_a_planted_id(door: tuple[Door, Env], wrig: WRig) -> None:
    """A planted orphan replaced by a NON-canary sensor under the same id between plant and dry run is
    still an orphan (the door lists it), but it is not the planter's: the whole batch is refused, 0 DELETEs."""
    from tests.e2e.test_p4c_foreign_delete import verify_canary_batch
    from tests.harness.canary import CanaryError
    d, _ = door
    cp = _canary_planter(wrig, ORPHANS)
    wrig.fb.dump["sensors"]["901"] = {**wrig.fb.dump["sensors"]["901"], "uniqueid": "00:17:88:01:real-sensor"}
    lst = d.dry_run(B, "ace")
    assert set(ORPHANS) <= {row_key(r) for r in lst.rows}  # the door alone WOULD delete it
    with pytest.raises(CanaryError, match="sensors/901"):
        verify_canary_batch(cp, d.select(lst, ORPHANS), _seen(wrig))
    assert not [w for w in wrig.fb.writes if w[0] == "DELETE"]


def test_live_guard_checks_every_cascade_victim(door: tuple[Door, Env], wrig: WRig) -> None:
    """A row whose cascade names a resource the planter did not create refuses the batch."""
    import dataclasses

    from tests.e2e.test_p4c_foreign_delete import verify_canary_batch
    from tests.harness.canary import CanaryError
    d, _ = door
    cp = _canary_planter(wrig, ORPHANS)
    lst = d.dry_run(B, "ace")
    rows = d.select(lst, ORPHANS)
    rows[0] = dataclasses.replace(rows[0], cascade=("/sensors/1",))  # a real Middle sensor, never planted
    with pytest.raises(CanaryError, match="sensors/1 "):
        verify_canary_batch(cp, rows, _seen(wrig))


def test_proxy_canary_check_compares_identity_not_address(tmp_path: Path) -> None:
    """The live run's proxy gate: a forwarded foreign DELETE (and each victim it garbage-collects) counts as a canary
    only if its journaled pre-image carries the identity the planter stamped there; the address alone is not enough."""
    import json as _json

    from tests.e2e.test_p4c_foreign_delete import non_canary_deletes
    from tests.harness.recording_proxy import ProxyLine
    led, jr = tmp_path / "led.jsonl", tmp_path / "j.jsonl"
    led.write_text("\n".join(_json.dumps(r) for r in (
        {"op": "intent", "n": 1, "cls": "sensors", "field": "uniqueid", "value": "p4c-aa"},
        {"op": "created", "n": 1, "cls": "sensors", "id": "901"},
        {"op": "intent", "n": 2, "cls": "resourcelinks", "field": "name", "value": "p4c-bb"},
        {"op": "created", "n": 2, "cls": "resourcelinks", "id": "5"})) + "\n")

    def journal(*pre: dict[str, Any]) -> None:
        jr.write_text("".join(_json.dumps({"kind": "intent", "payload": p}) + "\n" for p in pre))

    line = lambda a: ProxyLine(0.0, "DELETE", a, "", "Hue Bridge UI", "key:web", True, "foreign_delete_journaled_row")  # noqa: E731
    journal({"method": "DELETE", "path": "/sensors/901", "pre_image": {"uniqueid": "p4c-aa"}})
    assert non_canary_deletes([line("/sensors/901")], led, jr) == []
    journal({"method": "DELETE", "path": "/sensors/901", "pre_image": {"uniqueid": "00:17:88:01:real"}})
    assert non_canary_deletes([line("/sensors/901")], led, jr) == ["/sensors/901"]  # same address, not ours
    journal({"method": "DELETE", "path": "/resourcelinks/5", "pre_image": {"name": "p4c-bb"}},
            {"method": "CASCADE", "path": "/sensors/7", "cascade_of": "/resourcelinks/5", "pre_image": {"uniqueid": "x"}})
    assert non_canary_deletes([line("/resourcelinks/5")], led, jr) == ["/sensors/7"]  # its victim is not ours
    journal({"method": "CASCADE", "path": "/sensors/901", "cascade_of": "/resourcelinks/5",
             "pre_image": {"uniqueid": "p4c-aa"}})
    assert non_canary_deletes([line("/resourcelinks/5")], led, jr) == ["/resourcelinks/5"]
    jr.unlink()
    assert non_canary_deletes([line("/sensors/901")], led, jr) == ["/sensors/901"]  # no journaled pre-image: refused


def test_live_guard_binds_identity_to_the_approved_body(door: tuple[Door, Env], wrig: WRig,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.e2e.test_p4c_foreign_delete import verify_canary_batch
    from tests.harness.canary import CanaryError
    import copy

    d, _ = door
    cp = _canary_planter(wrig, ORPHANS)
    planted = copy.deepcopy(wrig.fb.dump["sensors"]["901"])
    wrig.fb.dump["sensors"]["901"]["uniqueid"] = "foreign-A"
    lst = d.dry_run(B, "ace")
    seen = _seen(wrig)
    original = cp._get
    monkeypatch.setattr(cp, "_get", lambda path: (200, planted) if path == "/sensors/901" else original(path))
    with pytest.raises(CanaryError, match="changed since the dry run"):
        verify_canary_batch(cp, d.select(lst, ORPHANS), seen)
    assert not [w for w in wrig.fb.writes if w[0] == "DELETE"]
    from tests.e2e.test_p4c_foreign_delete import _go as live_go
    with pytest.raises(WriteRefused, match="changed since the dry run"):
        live_go(d, lst, ORPHANS, cp, seen)
    assert not [w for w in wrig.fb.writes if w[0] == "DELETE"]
