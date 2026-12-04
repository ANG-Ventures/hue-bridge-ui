"""Test-rig recovery and locks: ten reproduced findings plus the cross-host lock gap.

  A  a failed exit recovery stays retryable: exit handler armed, RigLock held, and the retry opens a
     FRESH proxy + transport.
  B  cleanup order respects the writer: the sweep never force-reverts a `cleanup_pending` receipt,
     stand-ins are deleted only when resources are clean, and the leftover scan includes landed
     `lost_race` creates.
  C  identity + durability: canary identity lives in a field `mutate()` never writes, the ledger's
     first create fsyncs its dir, the store is archived checkpointed and with its WAL/SHM sidecars.
  L  RigLease: a bridge-side heartbeat sensor serializes rig runs ACROSS hosts.

Imports of the surface under test are inside each test, so each finding is red on its own before its fix.
"""

from __future__ import annotations

import atexit
import fcntl
import json
import os
import shutil
import sqlite3
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

import tests.compiler.conftest as cc
from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.core.address import Class, Resource
from hue_bridge_ui.core.receipts import OpOutcome, Receipt, ReceiptOp
from hue_bridge_ui.core.tag import tag_of
from hue_bridge_ui.writer.allowlist import Allowlist
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteFailed
from hue_bridge_ui.writer.journal import ReceiptStore
from hue_bridge_ui.writer.writer import BridgeWriter
from tests.compiler.harness import RESULTS
from tests.compiler.test_install import R, _plan, _sw, r  # noqa: F401  (r is the fixture)
from tests.compiler.test_rig_guard import Drill, _planter, drill, planter_rb  # noqa: F401  (fixtures)
from tests.compiler.test_identity_by_creation_tag import _mem, _rule_ids, _sensor_ids
from tests.fakebridge import PKI
from tests.harness.canary import CanaryError

B = DEV_BRIDGE
ALLOW = Allowlist(frozenset({B}), frozenset({B}))
_REJECT = [{"error": {"type": 901, "address": "/rules", "description": "internal error"}}]


def _tagged(rb: Any) -> list[str]:
    return sorted(f"{c}/{i}" for c in ("rules", "sensors") for i, b in rb.dump[c].items()
                  if tag_of(Resource(Class(c), i, b)) is not None)


# ======================================================================== A  retryable recovery
@pytest.fixture
def rig_gen(drill: Drill, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[Drill, Any, list[str]]]:
    """The REAL live `_rig` generator, driven in-process against the drill's served RuleBridge."""
    for k, v in drill.env.items():
        monkeypatch.setenv(k, v)
    monkeypatch.setenv("HUE_BRIDGE_UI_RIG_LEASE_HEARTBEAT_S", "0.2")
    calls: list[str] = []
    monkeypatch.setattr(atexit, "register", lambda f: calls.append("register"))
    monkeypatch.setattr(atexit, "unregister", lambda f: calls.append("unregister"))
    saved = dict(RESULTS)
    tmp = drill.tmp / "rigtmp"
    tmp.mkdir()
    gen = cc._rig("live", B, "127.0.0.1", drill.port, Path(drill.env["HUE_BRIDGE_UI_CA"]), drill.tmp / "web.key",
                  drill.tmp / "canary.key", b"", tmp, ALLOW, None)
    try:
        yield drill, gen, calls
    finally:
        drill.rb.reject_next = None
        _run_own_exit_path(saved)
        RESULTS.clear()
        RESULTS.update(saved)


def _run_own_exit_path(saved: dict[str, Any]) -> None:
    """Run the exit path THIS test's `_rig` registered, never one that was already in RESULTS before
    it (the session `crig`'s): running that mid-session releases crig and the restore below would
    then drop its results."""
    ep = RESULTS.get("_exit_path")
    if ep is not None and ep is not saved.get("_exit_path"):
        ep()


def _lock_free(sdir: Path) -> bool:
    fd = os.open(sdir / "rig.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        fcntl.flock(fd, fcntl.LOCK_UN)
        return True
    except BlockingIOError:
        return False
    finally:
        os.close(fd)


def test_failed_exit_recovery_keeps_handler_lock_and_retries_through_a_fresh_proxy(rig_gen: Any) -> None:
    """The teardown recovery cannot delete an
    install's rule (the bridge rejects it): the atexit handler stays registered, RigLock stays held,
    and the retry, run AFTER the run's proxy was shut down, still removes everything."""
    d, gen, calls = rig_gen
    rig = next(gen)
    base = _tagged(d.rb)
    sw = d.rb.add_sensor({"name": "standin", "type": "CLIPSwitch", "uniqueid": "standin-r3", "modelid": "x",
                          "swversion": "1", "manufacturername": "x"})
    rec = rig.backend.install(rig.backend.compile(_mem(sw, "r3"), rig.backend.view(B)))
    assert _rule_ids(rec) and sorted(set(_tagged(d.rb)) - set(base))
    d.rb.reject_next = lambda m, p, b: _REJECT if m == "DELETE" and p.startswith("/rules/") else None
    gen.close()  # the fixture teardown: proxy server stopped, transport closed
    assert RESULTS.get("swept") and any(str(x).startswith("FAILED") for x in RESULTS["swept"]), RESULTS.get("swept")
    assert "unregister" not in calls, "a failed recovery must keep the atexit fallback armed"
    assert not _lock_free(d.sdir), "RigLock released while the bridge is still dirty"
    assert (d.sdir / "light-8.json").exists()
    d.rb.reject_next = None
    RESULTS["_exit_path"]()  # the sessionfinish / atexit retry
    assert not [x for x in RESULTS["swept"] if str(x).startswith("FAILED")], RESULTS["swept"]
    assert sorted(set(_tagged(d.rb)) - set(base)) == [], _tagged(d.rb)
    assert not (d.sdir / "light-8.json").exists()
    assert _lock_free(d.sdir), "an ok retry releases RigLock"


# ======================================================================== B  cleanup ordering
def _open(r: R, sdir: Path) -> BridgeWriter:
    return BridgeWriter.open("127.0.0.1", B, r.keyfile, journal=sdir / "journal" / "j.jsonl", db=sdir / "state.db",
                             allowlist=ALLOW, ca_path=r.pki.ca, port=r.port, write_via=("127.0.0.1", r.pport, r.pca))


def test_sweep_never_force_reverts_a_cleanup_pending_receipt(r: R) -> None:
    """An install whose rule POST was lost (`unknown`) is left
    `cleanup_pending` by reap_partial (its sensors stay while the rule may still land). The sweep
    must not force-revert it: its sensors stay, and the sweep reports it FAILED (not clean)."""
    from hue_bridge_ui.bridge.client import BridgeError
    sw = _sw(r)
    plan = _plan(r, _mem(sw, "lost"))
    orig = r.w._session.send

    def send(m: str, path: str, body: Any = None) -> Any:
        if m == "POST" and path == "/rules":
            r.w._session.send = orig  # type: ignore[method-assign]
            raise BridgeError(f"{B}: ReadTimeout on {m} {path}")
        return orig(m, path, body)
    r.w._session.send = send  # type: ignore[method-assign, assignment]
    with pytest.raises(WriteFailed) as e:
        r.be.install(plan)
    rec = r.w.store.get(e.value.receipt_id)
    assert rec is not None and rec.source_snapshot.get("cleanup_pending") is True
    assert any(o.outcome is OpOutcome.unknown and o.addr.cls is Class.rules for o in rec.ops)
    sensors = [s for s in _sensor_ids(rec) if s in r.rb.dump["sensors"]]
    assert sensors, "precondition: the receipt's sensors are held back by the unresolved rule"
    out = cc._sweep(r.w)
    assert not any(x.startswith(f"reverted {rec.receipt_id}") for x in out), out
    assert all(s in r.rb.dump["sensors"] for s in sensors), "sensors of a pending receipt deleted"
    assert any(x.startswith(f"FAILED {rec.receipt_id}") for x in out), out


class _Planter:
    def __init__(self) -> None:
        self.cleaned = 0

    def adopt(self) -> list[tuple[str, str]]:
        return []

    def remove_referrers(self) -> list[str]:  # the recovery drops stand-in readers + links first
        return []

    def cleanup(self) -> list[str]:
        self.cleaned += 1
        return []


def test_standins_not_deleted_while_resource_cleanup_failed(r: R, tmp_path: Path) -> None:
    """A rule of ours could not be removed: the stand-ins it reads stay."""
    sdir = tmp_path / "sd"
    sdir.mkdir()
    w = _open(r, sdir)
    be = HueV1RulesBackend({B: w})
    be.install(be.compile(_mem(_sw(r), "keep"), be.view(B)))
    w.close()
    r.rb.reject_next = lambda m, p, b: _REJECT if m == "DELETE" and p.startswith("/rules/") else None
    p = _Planter()
    rec = cc.recover(lambda: _open(r, sdir), sdir, lambda: p)
    r.rb.reject_next = None
    assert not rec.resources_ok and not rec.ok
    assert p.cleaned == 0, "stand-ins deleted while a rule of ours is still on the bridge"


def test_canary_planter_init_failure_still_restores_light_8_and_sweeps(r: R, tmp_path: Path) -> None:
    """The canary credentials are unavailable, so the planter cannot be built. Light 8
    is still restored and the install sweep still runs; the recovery is reported dirty (the stand-ins are unknown)."""
    from tests.compiler.harness import LIGHT
    from tests.harness.rig_guard import LightGuard
    sdir = tmp_path / "sd"
    sdir.mkdir()
    pre = {"on": False, "bri": 77, "ct": 350, "colormode": "ct"}
    r.rb.dump["lights"][LIGHT]["state"].update({"on": True, "bri": 200})
    LightGuard(sdir, LIGHT).arm(pre)
    w = _open(r, sdir)
    be = HueV1RulesBackend({B: w})
    be.install(be.compile(_mem(_sw(r), "noplanter"), be.view(B)))
    w.close()
    base_rules = [x for x in _tagged(r.rb) if x.startswith("rules/")]
    assert base_rules

    def no_canary() -> None:
        raise FileNotFoundError("canary.key")
    rec = cc.recover(lambda: _open(r, sdir), sdir, no_canary)
    st = r.rb.dump["lights"][LIGHT]["state"]
    assert st["on"] is False and st["bri"] == 77, st
    assert rec.light_wrote and any(x.startswith("FAILED canary planter") for x in rec.swept), rec.lines
    assert [x for x in _tagged(r.rb) if x.startswith("rules/")] == [], "the sweep did not run"
    assert not rec.ok and LightGuard(sdir, LIGHT).armed(), "dirty: the pre-state stays for the next launch"


def test_leftover_scan_includes_landed_lost_race_creates(r: R, monkeypatch: pytest.MonkeyPatch) -> None:
    """A create recorded `lost_race` landed with its tag; a killed uninstall left
    it live. The leftover scan deletes it like an `ok` one (core.receipts.landed_create)."""
    rec = r.be.install(_plan(r, _mem(_sw(r), "lr")))
    sid = _sensor_ids(rec)[0]
    ops = tuple(ReceiptOp(o.addr, o.kind, o.pre_image, o.post_image,
                          OpOutcome.lost_race if (o.addr.cls is Class.sensors and o.addr.id == sid) else o.outcome,
                          o.written, o.tag) for o in rec.ops)
    fake = Receipt(rec.receipt_id, rec.bridge_id, rec.automation_id, rec.created_at, rec.principal, ops,
                   {**rec.source_snapshot, "cleanup_pending": False})  # first loop skips it: leftover scan only
    real = r.w.store.get
    monkeypatch.setattr(r.w.store, "get", lambda rid: fake if rid == rec.receipt_id else real(rid))
    out = cc._sweep(r.w)
    assert sid not in r.rb.dump["sensors"], out
    assert f"deleted leftover /sensors/{sid}" in out, out


# ======================================================================== C  identity + durability
def test_canary_identity_survives_every_mutation_family(planter_rb: Any, pki_dir: PKI) -> None:
    """A schedule's nonce lives in `description`, which no family writes; and
    `mutate()` refuses any write to a class's identity field (rules: `name`)."""
    rb = planter_rb[0]
    p0 = _planter(planter_rb, pki_dir)
    sch = p0.create("schedules", {"name": "canary sched", "status": "disabled", "autodelete": False,
                                  "localtime": "PT01:00:00", "command": {"address": "/api/0/sensors/1/state",
                                                                         "method": "PUT", "body": {"status": 4}}})
    rule = p0.create("rules", {"name": "canary rule", "status": "disabled", "conditions": [], "actions": []})
    p0.mutate("schedules", sch, "", {"name": "canary sched b"})  # the `name` family on a schedule
    with pytest.raises(CanaryError, match="identity"):
        p0.mutate("rules", rule, "", {"name": "renamed"})
    p0.created.clear()  # killed: only the ledger knows them
    p = _planter(planter_rb, pki_dir)
    assert sorted(p.adopt()) == sorted([("schedules", sch), ("rules", rule)])
    assert p.cleanup() == [] and sch not in rb.dump["schedules"] and rule not in rb.dump["rules"]


def test_ledger_first_create_fsyncs_parent_dir(planter_rb: Any, pki_dir: PKI, monkeypatch: pytest.MonkeyPatch) -> None:
    """The ledger FILE's directory entry is durable before the POST."""
    tmp = planter_rb[2]
    opened: dict[int, str] = {}
    synced: list[str] = []
    real_open, real_fsync = os.open, os.fsync

    def o(path: Any, flags: int, *a: Any) -> int:
        fd = real_open(path, flags, *a)
        opened[fd] = str(path)
        return fd

    def s(fd: int) -> None:
        synced.append(opened.get(fd, "?"))
        real_fsync(fd)
    monkeypatch.setattr(os, "open", o)
    monkeypatch.setattr(os, "fsync", s)
    p = _planter(planter_rb, pki_dir)
    p.create("sensors", {"name": "s", "type": "CLIPGenericStatus", "modelid": "HueBridgeUIStandIn", "swversion": "1",
                         "manufacturername": "t", "uniqueid": "hue-bridge-ui-x"})
    assert str(tmp) in synced, synced


def test_archive_moves_a_checkpointed_store_with_no_orphan_sidecars(r: R, tmp_path: Path) -> None:
    """A still-open handle keeps the WAL; the archive must still hold every
    committed row in state.db itself, and nothing of the store is left in the state dir."""
    sdir = tmp_path / "sd"
    sdir.mkdir()
    w = _open(r, sdir)
    # a second handle (a leaked one, or a process still exiting): the writer's close is then not the
    # last one, so SQLite neither checkpoints nor removes the WAL; the rows live only there
    held = sqlite3.connect(str(sdir / "state.db"))
    held.execute("SELECT count(*) FROM receipts").fetchone()
    be = HueV1RulesBackend({B: w})
    rec = be.install(be.compile(_mem(_sw(r), "arch"), be.view(B)))
    be.uninstall(rec)
    w.close()
    assert (sdir / "state.db-wal").exists() and (sdir / "state.db-wal").stat().st_size > 0
    try:
        out = cc.recover(lambda: _open(r, sdir), sdir, lambda: None)
    finally:
        held.close()
    assert out.ok, out.lines
    left = sorted(x.name for x in sdir.iterdir() if x.name.startswith("state.db"))
    assert left == [], f"store left in the state dir: {left}"
    arch = [d for d in (sdir / "archive").iterdir() if (d / "state.db").exists()]
    assert len(arch) == 1
    lone = tmp_path / "lone.db"
    shutil.copy(arch[0] / "state.db", lone)  # the db file ALONE, no sidecars
    ids = {rid for rid, _, _ in ReceiptStore(lone).all_rows()}
    assert rec.receipt_id in ids, "committed rows were left behind in the WAL"


# ======================================================================== L  cross-host lease
@pytest.fixture(autouse=True)
def _fast_drain(monkeypatch: pytest.MonkeyPatch) -> None:
    """The offline fake answers in ms, so these lease tests shrink the write drain bound (the rig
    floors `request_s` at it; the real 45 s floor is tested in test_rig_lease_reaping)."""
    import tests.harness.canary as canary
    monkeypatch.setattr(canary, "WRITE_DRAIN_S", 0.5)


def _lease(env: Any, pki: PKI, name: str, hb: float = 0.2) -> Any:
    from tests.harness.canary import RigLease
    _, _, tmp, port = env
    (tmp / name).mkdir(exist_ok=True)
    return RigLease("127.0.0.1", B, tmp / "canary.key", tmp / name / "lease.json", ca=pki.ca, port=port,
                    heartbeat_s=hb, request_s=0.5)


def _leases(rb: Any) -> list[str]:
    return [k for k, v in rb.dump["sensors"].items() if v.get("modelid") == "HueBridgeUIRigLease"]


def test_lease_refuses_while_another_host_beats(planter_rb: Any, pki_dir: PKI) -> None:
    rb = planter_rb[0]
    a = _lease(planter_rb, pki_dir, "host-a").acquire()
    try:
        with pytest.raises(RuntimeError, match="another rig run holds the bridge lease"):
            _lease(planter_rb, pki_dir, "host-b").acquire()
        assert _leases(rb) == [a.id], "the refused run must delete its own lease"
    finally:
        a.release()
    assert _leases(rb) == []
    b = _lease(planter_rb, pki_dir, "host-b").acquire()  # released: the other host may run now
    b.release()


def test_lease_of_a_dead_run_goes_stale_and_is_taken_over(planter_rb: Any, pki_dir: PKI) -> None:
    rb = planter_rb[0]
    dead = _lease(planter_rb, pki_dir, "host-a").acquire()
    dead._stop.set()  # SIGKILL: the beat stops, the sensor stays
    dead._thread.join(2)
    t0 = time.monotonic()
    b = _lease(planter_rb, pki_dir, "host-b").acquire()
    try:
        assert _leases(rb) == [b.id] and time.monotonic() - t0 < 5
    finally:
        b.release()
        dead._unlock()  # the process the SIGKILL stood for would have dropped its record lock fd


def test_lease_left_by_this_host_is_reclaimed_from_its_record(planter_rb: Any, pki_dir: PKI) -> None:
    rb = planter_rb[0]
    dead = _lease(planter_rb, pki_dir, "host-a", hb=30).acquire()
    dead._stop.set()
    dead._unlock()  # SIGKILL: the kernel drops the record's flock too
    old = json.loads(dead.record.read_text())["uniqueid"]
    assert old
    b = _lease(planter_rb, pki_dir, "host-a", hb=30)
    with pytest.raises(RuntimeError, match="ambiguous ownership"):
        b.acquire()
    assert rb.dump["sensors"][str(dead.id)]["uniqueid"] == old
    assert json.loads(b.record.read_text())["uniqueid"] == old




# ======================================================================== W  TERM in a POST window
def _wedge(r: R, sdir: Path, *, lands: bool) -> str:
    """Golden 08's TERM: the install's rule POST is lost (the response never comes back), so the
    receipt closes `cleanup_pending` with an `unknown` create. `lands`: the bridge still applies the
    POST after the writer's own look (the not-landed variant never reaches the bridge). Returns the
    receipt id; the writer is closed (its process is gone)."""
    from hue_bridge_ui.bridge.client import BridgeError
    w = _open(r, sdir)
    be = HueV1RulesBackend({B: w})
    plan = be.compile(_mem(_sw(r), "term"), be.view(B))
    orig = w._session.send
    late: list[Any] = []

    def send(m: str, path: str, body: Any = None) -> Any:
        if m == "POST" and path == "/rules":
            w._session.send = orig  # type: ignore[method-assign]
            late.append(body)
            raise BridgeError(f"{B}: ReadTimeout on {m} {path}")
        return orig(m, path, body)
    w._session.send = send  # type: ignore[method-assign, assignment]
    with pytest.raises(WriteFailed) as e:
        be.install(plan)
    rid = str(e.value.receipt_id)
    rec = w.store.get(rid)
    w.close()
    assert rec is not None and rec.source_snapshot.get("cleanup_pending") is True
    assert any(o.outcome is OpOutcome.unknown and o.addr.cls is Class.rules for o in rec.ops)
    if lands:
        rid_new = str(max((int(k) for k in r.rb.dump["rules"] if k.isdigit()), default=0) + 1)
        r.rb.dump["rules"][rid_new] = {**late[0], "owner": r.keyfile.read_text().strip(), "created": "2026-11-01T00:00:00",
                                       "lasttriggered": "none", "timestriggered": 0}  # the late POST, landed
    return rid


@pytest.mark.parametrize("lands", [False, True], ids=["not_landed", "landed"])
def test_unknown_create_settled_when_nothing_can_still_write(r: R, tmp_path: Path, lands: bool,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """Seen in a drill: every later recovery reported `cleanup_pending,
    left for the next reap` forever. With quiescence proven (`settle` -> None), the next launch
    settles the unknown create by tag and returns the bridge to baseline; without it, it stays."""
    base = r.ours_on_bridge()
    sdir = tmp_path / "sd"
    sdir.mkdir()
    rid = _wedge(r, sdir, lands=lands)
    assert r.ours_on_bridge() != base, "precondition: the install's sensors are on the bridge"
    p = _Planter()
    if not lands:  # without a quiescence proof an absent unknown create stays pending (fails closed)
        held = cc.recover(lambda: _open(r, sdir), sdir, lambda: p)
        assert not held.ok and any(rid in x and "cleanup_pending" in x for x in held.failures), held.lines
    rec = cc.recover(lambda: _open(r, sdir), sdir, lambda: p, settle=lambda: None)
    if lands:
        assert rec.ok, rec.lines
        assert r.ours_on_bridge() == base
        assert p.cleaned == 1
    else:
        assert not rec.ok, rec.lines
        assert any("operator recovery required" in x for x in rec.failures)
        assert r.ours_on_bridge() != base
        assert p.cleaned == 0
        assert (sdir / "state.db").exists()


def test_exit_path_never_settles_an_unknown_create(rig_gen: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The dying process may still have the
    POST in flight on the bridge. Its own exit recovery never settles; only a later launch does."""
    d, gen, _ = rig_gen
    rig = next(gen)
    seen: list[Any] = []
    real = cc.recover
    def spy(*a: Any, **k: Any) -> Any:
        seen.append(k.get("settle"))
        return real(*a, **k)
    monkeypatch.setattr(cc, "recover", spy)
    gen.close()
    assert seen and all(x is None for x in seen), "the exit recovery was given a settle proof"
    assert rig is not None


def test_refused_launch_leaves_no_lease_on_the_bridge(rig_gen: Any) -> None:
    """Each refused relaunch left a NEW lease sensor (sensors/49, 80). A launch
    whose preflight cannot clean must delete its own lease before it fails."""
    d, gen, _ = rig_gen
    d.sdir.mkdir(parents=True, exist_ok=True)
    w = BridgeWriter.open("127.0.0.1", B, d.tmp / "web.key", journal=d.sdir / "journal" / "j.jsonl",
                          db=d.sdir / "state.db", allowlist=ALLOW, ca_path=Path(d.env["HUE_BRIDGE_UI_CA"]), port=d.port)
    be = HueV1RulesBackend({B: w})
    sw = d.rb.add_sensor({"name": "standin", "type": "CLIPSwitch", "uniqueid": "standin-rf", "modelid": "x",
                          "swversion": "1", "manufacturername": "x"})
    be.install(be.compile(_mem(sw, "rf"), be.view(B)))  # a dead run's install, left in the state dir
    w.close()
    d.rb.reject_next = lambda m, p, b: _REJECT if m == "DELETE" and p.startswith("/rules/") else None
    with pytest.raises(BaseException, match="preflight could not clean"):
        next(gen)
    assert [k for k, v in d.rb.dump["sensors"].items() if v.get("modelid") == "HueBridgeUIRigLease"] == [], \
        "a refused launch left its lease on the bridge"
    assert _lock_free(d.sdir)
    d.rb.reject_next = None


# ======================================================================== L2  lease protocol
def test_lease_rejects_invalid_timing_before_touching_the_bridge(planter_rb: Any, pki_dir: PKI) -> None:
    """Heartbeat_s=0 made the watch window 0 and deleted a live lease."""
    rb = planter_rb[0]
    for hb in (0.0, -1.0, float("nan"), float("inf")):
        with pytest.raises(ValueError):
            _lease(planter_rb, pki_dir, "x", hb=hb)
    assert _leases(rb) == []


def test_lease_watch_uses_the_holders_cadence(planter_rb: Any, pki_dir: PKI) -> None:
    """A holder beating every 1.5 s is live; a contender with a
    0.2 s cadence must not call it stale after its own 0.6 s window."""
    rb = planter_rb[0]
    a = _lease(planter_rb, pki_dir, "host-a", hb=1.5).acquire()
    try:
        with pytest.raises(RuntimeError, match="another rig run holds the bridge lease"):
            _lease(planter_rb, pki_dir, "host-b", hb=0.2).acquire()
        assert _leases(rb) == [a.id], "the holder's live lease was deleted as stale"
    finally:
        a.release()


def test_release_never_deletes_a_reused_lease_id(planter_rb: Any, pki_dir: PKI) -> None:
    """A paused, B reaped A's lease and the bridge reused the id; A's release
    must not delete the replacement, and A's beat must not write it."""
    rb = planter_rb[0]
    a = _lease(planter_rb, pki_dir, "host-a", hb=0.2).acquire()
    rid = a.id
    rb.dump["sensors"][rid] = {**rb.dump["sensors"][rid], "uniqueid": "someone-else", "state": {"status": 7}}
    time.sleep(0.6)
    assert rb.dump["sensors"][rid]["state"]["status"] == 7, "beat wrote a sensor that is not ours"
    assert a.fence() is not None, "ownership loss not detected"
    a.release()
    assert rid in rb.dump["sensors"] and rb.dump["sensors"][rid]["uniqueid"] == "someone-else"


def test_lease_fences_writes_when_beats_are_not_confirmed(planter_rb: Any, pki_dir: PKI) -> None:
    """Beats answered with a Hue error are not confirmations; past
    stale_after * heartbeat_s the holder fences itself (latched) and its planter refuses writes."""
    rb = planter_rb[0]
    a = _lease(planter_rb, pki_dir, "host-a", hb=0.2).acquire()
    try:
        assert a.fence() is None
        real = rb.v1_write
        busy = [{"error": {"type": 901, "address": f"/sensors/{a.id}/state", "description": "busy"}}]
        rb.v1_write = lambda m, path, body: (200, busy) if m == "PUT" and path.endswith(f"/sensors/{a.id}/state") \
            else real(m, path, body)
        try:
            time.sleep(1.2)
            assert a.fence() is not None
        finally:
            rb.v1_write = real
        time.sleep(0.5)
        assert a.fence() is not None, "a fence must latch"
        from tests.harness.canary import CanaryPlanter
        _, _, tmp, port = planter_rb
        p = CanaryPlanter("127.0.0.1", B, tmp / "canary.key", ca=pki_dir.ca, port=port, fence=a.fence)
        with pytest.raises(CanaryError, match="lease lost"):
            p.create("sensors", {"name": "x", "type": "CLIPGenericFlag", "modelid": "x", "manufacturername": "x",
                                 "swversion": "1"})
    finally:
        rb.reject_next = None
        a.release()


def test_fenced_proxy_refuses_every_write_before_the_bridge_sees_it(r: R) -> None:
    """Every rig write (run, preflight, exit recovery) goes
    through a RecordingProxy; once the lease fence is set, none reaches the bridge."""
    lost: list[str] = []
    r.px.fence = lambda: lost[0] if lost else None
    before = len(r.rb.writes)
    lost.append("no confirmed heartbeat for 15 s")
    with pytest.raises(Exception):
        r.be.install(_plan(r, _mem(_sw(r), "fenced")))
    assert [x for x in r.rb.writes[before:] if x[0] in ("PUT", "POST", "DELETE")] == [], r.rb.writes[before:]
    assert any(ln.reason == "lease_lost" for ln in r.px.lines)
    r.px.fence = None


def test_heartbeat_rechecks_the_fence_after_its_identity_read(planter_rb: Any, pki_dir: PKI,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """A fence latched while the identity GET was in flight stops the PUT."""
    import httpx
    rb = planter_rb[0]
    a = _lease(planter_rb, pki_dir, "host-a", hb=0.2).acquire()
    a._stop.set()
    assert a._thread is not None
    a._thread.join(2)
    rid = a.id
    puts: list[str] = []
    real_get, real_put = httpx.Client.get, httpx.Client.put

    def get(self: Any, url: Any, **k: Any) -> Any:
        out = real_get(self, url, **k)
        if str(url).endswith(f"/sensors/{rid}"):
            a._lose("latched by the main thread during the GET")
        return out

    def put(self: Any, url: Any, **k: Any) -> Any:
        puts.append(str(url))
        return real_put(self, url, **k)
    monkeypatch.setattr(httpx.Client, "get", get)
    monkeypatch.setattr(httpx.Client, "put", put)
    a._stop.clear()
    a._beat()  # one loop: GET (fence latches) -> must return before the PUT
    assert not [u for u in puts if u.endswith(f"/sensors/{rid}/state")], puts
    monkeypatch.undo()
    a.release()
    assert rb is not None


def test_sweep_treats_a_receipt_whose_creates_are_all_gone_as_clean(r: R) -> None:
    """A TERM drill (2026-10-31 23:02): an earlier sweep's leftover scan deleted an install's
    rules and the golden scenes by tag, but their receipts were never marked reverted, so every
    later recovery force-reverted them, hit `target_missing`, and the state dir never ran again."""
    rec = r.be.install(_plan(r, _mem(_sw(r), "gone")))
    for o in rec.ops:  # removed by tag outside a revert, as the leftover scan does
        r.rb.dump[o.addr.cls.value].pop(o.addr.id, None)
    out = cc._sweep(r.w)
    assert not [x for x in out if x.startswith("FAILED")], out
    assert any(x.startswith(f"gone {rec.receipt_id}") for x in out), out


@pytest.mark.parametrize("cls", ["rules", "schedules"])
def test_recovery_adopts_stand_in_referrers_only_after_quiescence(r: R, tmp_path: Path, cls: str) -> None:
    """A killed planter's reader POST (only its ledger intent survived) lands while
    `settle()` establishes quiescence. Adopting before that misses it: the sweep then meets a canary reader of one
    of our sensors (reverse_ref) and the recovery is dirty. Quiescence first, then adopt + drop referrers."""
    from tests.harness.canary import CanaryPlanter
    from tests.fakebridge import synthetic_key
    sdir = tmp_path / "sd"
    sdir.mkdir()
    canary = synthetic_key()
    r.rb.extra_keys[canary] = "canary"
    (tmp_path / "canary.key").write_text(canary + "\n")
    w = _open(r, sdir)
    be = HueV1RulesBackend({B: w})
    rec0 = be.install(be.compile(_mem(_sw(r), "late"), be.view(B)))
    w.close()
    mem = _sensor_ids(rec0)[-1]
    nonce, value = "0decaf01", "canary-late-0decaf01"
    field = "description" if cls == "schedules" else "name"
    with (sdir / "canary.jsonl").open("a") as f:  # the killed planter: intent fsynced, POST in flight
        f.write(json.dumps({"op": "intent", "n": 1, "cls": cls, "field": field, "value": value, "nonce": nonce,
                            "links": None}) + "\n")
    late = {"rules": {"name": value, "owner": canary, "status": "enabled", "recycle": False, "created": "2026",
                      "conditions": [{"address": f"/sensors/{mem}/state/status", "operator": "eq", "value": "9"}],
                      "actions": [{"address": f"/sensors/{mem}/state", "method": "PUT", "body": {"status": 2}}]},
            "schedules": {"name": "late", "description": value, "localtime": "W127/T10:00:00", "status": "enabled",
                          "command": {"address": f"/api/{canary}/sensors/{mem}/state", "method": "PUT",
                                      "body": {"status": 2}}}}[cls]

    def settle() -> None:  # the quiescence wait: the in-flight POST lands now
        r.rb.dump[cls]["77"] = json.loads(json.dumps(late))
    rec = cc.recover(lambda: _open(r, sdir), sdir, lambda: CanaryPlanter(
        "127.0.0.1", B, tmp_path / "canary.key", ca=r.pki.ca, port=r.port, ledger=sdir / "canary.jsonl"),
        settle=settle)
    assert rec.ok, rec.lines
    assert "77" not in r.rb.dump[cls] and mem not in r.rb.dump["sensors"]
