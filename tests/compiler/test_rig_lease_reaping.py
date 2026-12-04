"""Test-rig lease reaping (these gate INSTALL_GATE_OPEN).

  X  a lease deleter that may have stalled past its own fence never sends the DELETE, and an owner
     whose lease is deleted under it notices on that beat.
  F  the fence fails closed: after release and after the planter's
     ledger fsync.
  T  the takeover window always covers the real write drain bound.
  S  settling an unknown create waits the full grace on the monotonic clock.
  R  the leftover scan keeps sensors once a leftover rule delete failed; a proxy
     reopen drains in-flight forwards first; `rig_gen` never runs an exit path it
     did not register.

Every test here was red before its fix.
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest

import tests.compiler.conftest as cc
from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.core.address import Class
from tests._fixtures import DEV_BRIDGE
from tests.compiler.harness import RESULTS
from tests.compiler.test_install import R, _plan, _sw, r  # noqa: F401  (r is the fixture)
from tests.compiler.test_rig_guard import drill, planter_rb  # noqa: F401  (fixtures)
from tests.compiler.test_rig_recovery_and_locks import _Planter, _open, _wedge, rig_gen  # noqa: F401
from tests.compiler.test_identity_by_creation_tag import _mem, _rule_ids, _sensor_ids
from tests.fakebridge import PKI
from tests.harness.canary import CanaryError, CanaryPlanter, RigLease, post_via_proxy

B = DEV_BRIDGE
_REJECT = [{"error": {"type": 901, "address": "/rules", "description": "internal error"}}]
_LEASE = {"type": "CLIPGenericStatus", "modelid": "HueBridgeUIRigLease", "manufacturername": "hue-bridge-ui-test",
          "swversion": "1.0"}


def _lease(env: Any, pki: PKI, name: str, hb: float = 0.2) -> RigLease:
    _, _, tmp, port = env
    (tmp / name).mkdir(exist_ok=True)
    return RigLease("127.0.0.1", B, tmp / "canary.key", tmp / name / "lease.json", ca=pki.ca, port=port,
                    heartbeat_s=hb, request_s=45.0)


def _leases(rb: Any) -> dict[str, str]:
    return {k: v["uniqueid"] for k, v in rb.dump["sensors"].items() if v.get("modelid") == "HueBridgeUIRigLease"}


def _stall_after_get(monkeypatch: pytest.MonkeyPatch, suffix: str, then: Any) -> list[str]:
    """After the FIRST GET of a URL ending in `suffix` returns, run `then()` (the process stall and
    whatever another host does meanwhile), then hand the response back. Records every DELETE."""
    real_get, real_delete = httpx.Client.get, httpx.Client.delete
    fired: list[bool] = []
    deletes: list[str] = []

    def get(self: Any, url: Any, **k: Any) -> Any:
        out = real_get(self, url, **k)
        if str(url).endswith(suffix) and not fired:
            fired.append(True)
            then()
        return out

    def delete(self: Any, url: Any, **k: Any) -> Any:
        deletes.append(str(url))
        return real_delete(self, url, **k)
    monkeypatch.setattr(httpx.Client, "get", get)
    monkeypatch.setattr(httpx.Client, "delete", delete)
    return deletes


# ======================================================================== X  cross-host deletion
def test_stalled_reaper_never_deletes_a_live_lease_at_a_reused_id(planter_rb: Any, pki_dir: PKI,
                                                                   monkeypatch: pytest.MonkeyPatch) -> None:
    """B judged lease X stale and read X's uniqueid at
    its id; B then stalls past its own fence while X is reaped and the bridge hands the id to C, a
    LIVE run's lease. B's DELETE would remove C, and C's run would go on unfenced next to B's."""
    rb = planter_rb[0]
    stale = rb.add_sensor({**_LEASE, "name": "hue_bridge_ui lease 200 3 45000", "uniqueid": "hue-bridge-ui-lease-dead",
                           "state": {"status": 1}})
    b = _lease(planter_rb, pki_dir, "host-b")

    def stall() -> None:  # SIGSTOP-like: B's beats stop too, then X is reaped and its id reused
        b._stop.set()
        if b._thread is not None:
            b._thread.join(2)
        time.sleep(b.stale_after * b.heartbeat_s + 0.3)
        rb.dump["sensors"][stale] = {**_LEASE, "name": "hue_bridge_ui lease 5000 3 45000",
                                     "uniqueid": "hue-bridge-ui-lease-live-c", "state": {"status": 9}}
    monkeypatch.setattr(RigLease, "_window", lambda self, body: 0.5)  # X is stale after 0.5 s
    deletes = _stall_after_get(monkeypatch, f"/sensors/{stale}", stall)
    with pytest.raises(RuntimeError, match="lost while acquiring"):
        b.acquire()
    assert not [u for u in deletes if u.endswith(f"/sensors/{stale}")], deletes
    assert rb.dump["sensors"].get(stale, {}).get("uniqueid") == "hue-bridge-ui-lease-live-c", "a live lease was deleted"


def test_release_after_a_stall_never_deletes_a_reused_id(planter_rb: Any, pki_dir: PKI,
                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """Deletion race: A's release reads its own uniqueid, stalls past
    its fence, B reaps A's lease and the bridge reuses the id. A must not send the DELETE."""
    rb = planter_rb[0]
    a = _lease(planter_rb, pki_dir, "host-a").acquire()
    rid = str(a.id)

    def stall() -> None:
        time.sleep(a.stale_after * a.heartbeat_s + 0.3)
        rb.dump["sensors"][rid] = {**_LEASE, "name": "hue_bridge_ui lease 5000 3 45000", "uniqueid": "hue-bridge-ui-lease-b",
                                   "state": {"status": 4}}
    a._stop.set()  # beats already stopped (as release does first), so the hooked GET is release's own
    assert a._thread is not None
    a._thread.join(2)
    deletes = _stall_after_get(monkeypatch, f"/sensors/{rid}", stall)
    a._last_ok = time.monotonic()  # the last beat was just confirmed: release starts owned
    a.release()
    assert not [u for u in deletes if u.endswith(f"/sensors/{rid}")], deletes
    assert rb.dump["sensors"][rid]["uniqueid"] == "hue-bridge-ui-lease-b"
    assert a.record.exists(), "an undeleted lease must stay named in this host's record"


def test_owner_notices_its_lease_deleted_between_beat_read_and_write(planter_rb: Any, pki_dir: PKI,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """Second half: the bridge answers the beat PUT with error 3 (another host
    deleted the lease after the identity GET). The owner fences on THAT beat, not 3 beats later."""
    rb = planter_rb[0]
    a = _lease(planter_rb, pki_dir, "host-a", hb=1.0).acquire()
    rid = str(a.id)
    a._stop.set()
    assert a._thread is not None
    a._thread.join(3)
    a._last_ok = time.monotonic()
    real_get, real_put = httpx.Client.get, httpx.Client.put

    def get(self: Any, url: Any, **k: Any) -> Any:
        out = real_get(self, url, **k)
        if str(url).endswith(f"/sensors/{rid}"):
            rb.dump["sensors"].pop(rid, None)  # another host's DELETE lands now
        return out

    def put(self: Any, url: Any, **k: Any) -> Any:
        a._stop.set()  # one beat only
        return real_put(self, url, **k)
    monkeypatch.setattr(httpx.Client, "get", get)
    monkeypatch.setattr(httpx.Client, "put", put)
    a._stop.clear()
    a._beat()
    monkeypatch.undo()
    assert time.monotonic() - a._last_ok < a.stale_after * a.heartbeat_s, "precondition: inside the fence interval"
    assert a.fence() is not None, "the owner did not notice its lease was deleted"
    a.release()


def test_reclaiming_this_hosts_record_lease_after_a_stall_never_deletes_a_reused_id(
        planter_rb: Any, pki_dir: PKI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Class sweep: acquire() reclaims the lease its record names (a dead run on THIS
    host) with the same GET -> DELETE. A stall between them must not delete a reused id."""
    rb = planter_rb[0]
    dead = _lease(planter_rb, pki_dir, "host-a", hb=30).acquire()
    dead._stop.set()
    dead._unlock()  # SIGKILL: the kernel drops the record's flock too
    rid = str(dead.id)

    def stall() -> None:
        time.sleep(RigLease.DELETE_GAP_S + 0.3)
        rb.dump["sensors"][rid] = {**_LEASE, "name": "hue_bridge_ui lease 5000 3 45000", "uniqueid": "hue-bridge-ui-lease-live",
                                   "state": {"status": 2}}
    stop = threading.Event()

    def beat() -> None:  # the reused id is a LIVE run's lease on another host
        while not stop.wait(0.05):
            s = rb.dump["sensors"].get(rid)
            if s is not None and s.get("uniqueid") == "hue-bridge-ui-lease-live":
                s["state"]["status"] = s["state"]["status"] % 1000 + 1
    threading.Thread(target=beat, daemon=True).start()
    rb.dump["sensors"][rid] = {**_LEASE, "name": "hue_bridge_ui lease 5000 3 45000", "uniqueid": "hue-bridge-ui-lease-live",
                               "state": {"status": 2}}
    deletes = _stall_after_get(monkeypatch, f"/sensors/{rid}", stall)
    b = _lease(planter_rb, pki_dir, "host-a", hb=30)
    monkeypatch.setattr(RigLease, "_window", lambda self, body: 0.5)
    try:  # the stalled reclaim refuses and keeps the record (the class sweep), never deletes
        with pytest.raises(RuntimeError, match="could not reap this host's recorded lease"):
            b.acquire()
    finally:
        stop.set()
        monkeypatch.undo()
    assert not [u for u in deletes if u.endswith(f"/sensors/{rid}")], deletes
    assert rb.dump["sensors"][rid]["uniqueid"] == "hue-bridge-ui-lease-live"
    assert b.record.exists(), "a refused reclaim dropped the only pointer to this host's lease"


def test_record_reclaim_never_deletes_an_id_reused_within_the_gap(
        planter_rb: Any, pki_dir: PKI, monkeypatch: pytest.MonkeyPatch) -> None:
    """Another host was ALREADY finishing its stale watch when
    this host read its dead run's lease. Reaping and ID reuse need no new watch window."""
    rb = planter_rb[0]
    dead = _lease(planter_rb, pki_dir, "host-a", hb=30).acquire()
    dead._stop.set()
    assert dead._thread is not None
    dead._thread.join(2)
    dead._unlock()  # the record survives SIGKILL, but its flock does not
    rid = str(dead.id)
    replacement = "hue-bridge-ui-lease-other-host-live"

    def reuse() -> None:
        # The other contender's watch started before our GET. Its DELETE and a new
        # create land immediately after that GET, well inside DELETE_GAP_S.
        rb.dump["sensors"][rid] = {**_LEASE, "name": "hue_bridge_ui lease 5000 3 45000",
                                   "uniqueid": replacement, "state": {"status": 9}}

    # Reclaim now refuses before any identity GET; replacement may already exist
    # when it starts, rather than requiring the obsolete GET hook to run.
    reuse()
    deletes = _stall_after_get(monkeypatch, f"/sensors/{rid}", reuse)
    contender = _lease(planter_rb, pki_dir, "host-a", hb=30)
    try:
        try:
            contender.acquire()
        except RuntimeError:
            pass  # fail-closed refusal is acceptable; deleting the replacement is not
        assert not [u for u in deletes if u.endswith(f"/sensors/{rid}")], deletes
        assert rb.dump["sensors"].get(rid, {}).get("uniqueid") == replacement
    finally:
        contender.release()


def test_recorded_lease_reclaim_is_serialized_against_a_live_holder_of_the_record(
        planter_rb: Any, pki_dir: PKI) -> None:
    """The record reclaim deleted by id on the bare assumption that
    the caller holds the host flock. A second RigLease on the SAME record while the first is live
    (no RigLock around it) read the live run's uniqueid and deleted its lease. RigLease must
    serialize the reclaim itself: refuse while the record's holder is alive, delete nothing."""
    rb = planter_rb[0]
    a = _lease(planter_rb, pki_dir, "host-a", hb=30).acquire()
    try:
        rid, uid = str(a.id), str(a.uniqueid)
        b = _lease(planter_rb, pki_dir, "host-a", hb=30)  # same record path, a live holder
        with pytest.raises(RuntimeError, match="holds the rig lease record"):
            b.acquire()
        assert rb.dump["sensors"].get(rid, {}).get("uniqueid") == uid, "a live run's recorded lease was deleted"
        assert _leases(rb) == {rid: uid}, "the refused acquire left a lease"
        assert a.fence() is None
    finally:
        a.release()
    c = _lease(planter_rb, pki_dir, "host-a", hb=30).acquire()  # released: the record is free again
    c.release()


def test_stale_lease_reap_refused_aborts_the_acquire(planter_rb: Any, pki_dir: PKI,
                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """A stale lease whose DELETE was refused (gap overrun)
    stayed on the bridge while acquire went on as if it had been reaped."""
    rb = planter_rb[0]
    stale = rb.add_sensor({**_LEASE, "name": "hue_bridge_ui lease 200 3 45000", "uniqueid": "hue-bridge-ui-lease-dead2",
                           "state": {"status": 1}})
    monkeypatch.setattr(RigLease, "_window", lambda self, body: 0.5)
    real = RigLease._delete

    def delete(self: RigLease, c: Any, rid: str, uid: str, guard: Any = None) -> str:
        return "refused" if rid == stale else real(self, c, rid, uid, guard)  # this reap overran its gap
    monkeypatch.setattr(RigLease, "_delete", delete)
    b = _lease(planter_rb, pki_dir, "host-b")
    with pytest.raises(RuntimeError, match="could not reap"):
        b.acquire()
    assert _leases(rb) == {stale: "hue-bridge-ui-lease-dead2"}, "the refused acquire left its own lease"


# ======================================================================== F  fail-closed fence
def test_released_lease_fences_a_retained_planter(planter_rb: Any, pki_dir: PKI) -> None:
    """Release, another host acquires, the old planter writes."""
    rb, _, tmp, port = planter_rb
    a = _lease(planter_rb, pki_dir, "host-a").acquire()
    p = CanaryPlanter("127.0.0.1", B, tmp / "canary.key", ca=pki_dir.ca, port=port, fence=a.fence)
    a.release()
    b = _lease(planter_rb, pki_dir, "host-b").acquire()
    try:
        before = len(rb.dump["sensors"])
        with pytest.raises(CanaryError, match="lease"):
            p.create("sensors", {"name": "x", "type": "CLIPGenericFlag", "modelid": "x", "manufacturername": "x",
                                 "swversion": "1"})
        assert len(rb.dump["sensors"]) == before
    finally:
        b.release()


def test_planter_rechecks_the_fence_after_its_ledger_fsync(planter_rb: Any, pki_dir: PKI) -> None:
    """The fence latches while `_note` blocks; the POST must not be sent."""
    rb, _, tmp, port = planter_rb
    lost: list[str] = []
    p = CanaryPlanter("127.0.0.1", B, tmp / "canary.key", ca=pki_dir.ca, port=port, ledger=tmp / "c.jsonl",
                      fence=lambda: lost[0] if lost else None)
    real = p._note

    def note(rec: dict[str, Any]) -> None:
        real(rec)
        lost.append("no confirmed heartbeat for 15 s")  # latched during the fsync
    p._note = note  # type: ignore[method-assign]
    before = len(rb.dump["sensors"])
    with pytest.raises(CanaryError, match="lease lost"):
        p.create("sensors", {"name": "x", "type": "CLIPGenericFlag", "modelid": "x", "manufacturername": "x",
                             "swversion": "1"})
    assert len(rb.dump["sensors"]) == before


# ======================================================================== T  takeover window
def test_lease_refuses_a_request_bound_below_the_write_drain(planter_rb: Any, pki_dir: PKI) -> None:
    """Request_s=0.5 would let a contender take over while an
    admitted write (15 s per transport phase) is still in flight."""
    _, _, tmp, port = planter_rb
    for rq in (0.5, 14.9, 20.0):
        with pytest.raises(ValueError, match="request_s"):
            RigLease("127.0.0.1", B, tmp / "canary.key", tmp / "l.json", ca=pki_dir.ca, port=port, request_s=rq)


def test_window_never_shorter_than_the_write_drain_whatever_the_holder_advertises(planter_rb: Any,
                                                                                  pki_dir: PKI) -> None:
    _, _, tmp, port = planter_rb
    lz = RigLease("127.0.0.1", B, tmp / "canary.key", tmp / "l.json", ca=pki_dir.ca, port=port)
    beats = (3 + 2) * 5.0  # the contender's own default cadence dominates a 0.2 s holder
    assert lz._window({"name": "hue_bridge_ui lease 200 3 500"}) >= beats + 45.0


# ======================================================================== S  monotonic settle grace
def test_settle_waits_the_full_grace_after_a_wall_clock_step(r: R, tmp_path: Path,
                                                             monkeypatch: pytest.MonkeyPatch) -> None:
    """The host clock jumps +120 s between the failed run and the relaunch. The
    receipt then looks 'old', but the POST may still be executing: the grace is still waited in full."""
    sdir = tmp_path / "sd"
    sdir.mkdir()
    _wedge(r, sdir, lands=False)

    class Ahead(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:  # type: ignore[override]
            return datetime.now(tz) + timedelta(seconds=120)
    monkeypatch.setattr(cc, "datetime", Ahead)
    rec = cc.recover(lambda: _open(r, sdir), sdir, lambda: _Planter(), settle=lambda: None)
    assert not rec.ok, rec.lines
    assert any("operator recovery required" in x for x in rec.failures)
    assert (sdir / "state.db").exists()


# ======================================================================== R  rig teardown ordering
def test_leftover_scan_keeps_sensors_after_a_failed_rule_delete(r: R) -> None:
    """A leftover rule could not be deleted; the sensor it reads must stay. At
    53d0f5d1 the writer's own DEPENDENCY check refused that delete (so the bridge kept it), but the scan
    still SENT it: its invariant rested on a writer check. The scan itself must not ask."""
    rec = r.be.install(_plan(r, _mem(_sw(r), "lo")))
    rule, sensor = _rule_ids(rec)[0], _sensor_ids(rec)[0]
    asked: list[str] = []
    real = r.w.execute

    def execute(plan: Any, **k: Any) -> Any:
        if plan.automation_id == "golden:sweep":
            asked.extend(f"{o.addr.cls.value}/{o.addr.id}" for o in plan.ops)
        return real(plan, **k)
    r.w.execute = execute  # type: ignore[method-assign]
    r.rb.reject_next = lambda m, p, b: _REJECT if m == "DELETE" and p.startswith("/rules/") else None
    try:
        out = cc._sweep(r.w)
    finally:
        r.rb.reject_next = None
        r.w.execute = real  # type: ignore[method-assign]
    assert f"sensors/{sensor}" not in asked, (asked, out)
    assert rule in r.rb.dump["rules"], "precondition: the rule delete failed"
    assert sensor in r.rb.dump["sensors"], out
    assert f"deleted leftover /sensors/{sensor}" not in out, out
    assert any(x.startswith(f"FAILED leftover /sensors/{sensor}") for x in out), out


def test_proxy_reopen_drains_an_in_flight_forward_first(r: R) -> None:
    """`recover_fresh` reopens the proxy transport under a handler still
    forwarding a POST. The reopen must wait for it, so the line settles `ok` and the create is in
    the proxy's index, instead of `unknown:` with the bridge still applying it."""
    started = threading.Event()

    def slow(m: str, p: str, b: Any) -> None:
        if m == "POST" and p == "/sensors":
            started.set()
            time.sleep(1.0)
        return None
    r.rb.reject_next = slow
    out: list[Any] = []

    def post() -> None:  # through the exempt harness helper (the write-door scan: no raw mutator in a test file)
        out.append(post_via_proxy(r.pport, r.pca, B, r.keyfile, "/sensors",
                                  {"name": "m", "type": "CLIPGenericStatus", "modelid": "HueBridgeUIMemory",
                                   "manufacturername": "x", "swversion": "1", "uniqueid": "m-1"}))
    t = threading.Thread(target=post)
    t.start()
    try:
        assert started.wait(5)
        r.px.reopen()
        assert r.px.in_flight() == 0, "reopen returned with a forward still in flight"
        line = [ln for ln in r.px.lines if ln.method == "POST"][-1]
        assert line.outcome == "ok", line
    finally:
        t.join(10)
        r.rb.reject_next = None
    sid = str(out[0][0]["success"]["id"])
    assert r.px.index.lookup(B, Class.sensors, sid) is not None


@pytest.fixture
def session_exit_path() -> Any:
    """Stands in for the session `crig`'s exit path, registered before this test's rig_gen."""
    calls: list[int] = []
    prev = RESULTS.get("_exit_path")
    RESULTS["_exit_path"] = lambda: calls.append(1)
    yield calls
    if prev is None:
        RESULTS.pop("_exit_path", None)
    else:
        RESULTS["_exit_path"] = prev
    assert calls == [], "rig_gen's teardown ran the session rig's exit path"


def test_rig_gen_teardown_leaves_the_session_rigs_exit_path_alone(session_exit_path: Any, rig_gen: Any) -> None:
    """This test's generator never registers an exit path (never started)."""
    _, gen, _ = rig_gen
    assert gen is not None
