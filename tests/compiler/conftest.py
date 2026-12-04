"""Compiler rigs.

Offline (default): `RuleBridge` (writable fake + v1 rule engine + virtual clock) behind the real
TLS pin; `BridgeWriter` writes through the recording proxy, exactly like the live tier.

Live (`--mode acceptance`): the dev bridge only (`EC5EEDFFFEAF55DC`, or `--bridge`).
Needs the e2e env: `HUE_BRIDGE_UI_BRIDGES=<id>@<ip>`, `HUE_BRIDGE_UI_KEYFILE_<id>`,
`HUE_BRIDGE_UI_CANARY_KEYFILE_<id>`, `HUE_BRIDGE_UI_WRITABLE_BRIDGES` + `HUE_BRIDGE_UI_TEST_DESTRUCTIVE_BRIDGES`
naming the bridge (fail closed), `HUE_BRIDGE_UI_TOKEN_SALT_FILE` optional. Every Hue Bridge UI write goes
BridgeWriter -> recording proxy -> bridge. Stand-in sensors (the "button") are created, fired
and deleted by `CanaryPlanter` with the `hue_bridge_ui#canary` key: they are foreign to Hue Bridge UI and
no real switch's rules are ever fired. Light 8 / group 82 (the test light) is restored on exit.
"""

from __future__ import annotations

import atexit
import json
import os
import sqlite3
import sys
import time
from collections.abc import Iterator, Mapping
from contextlib import nullcontext
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.bridge.client import DEFAULT_CA, ReadOnlyBridgeClient, hmac8
from hue_bridge_ui.writer.allowlist import Allowlist
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.core.address import Address, Class, Resource, canonical
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, landed_create
from hue_bridge_ui.core.tag import recorded_tag, tag_of
from hue_bridge_ui.writer.writer import BridgeWriter, Op, Plan
from tests.compiler.harness import GOLDEN_COUNT, GROUP, LIGHT, RESULTS, Result, load_goldens, restore_light
from tests.compiler.rulesim import RuleBridge
from tests.conftest import raw_dump
from tests.e2e.rig import group_scope_error
from tests.fakebridge import PKI, FakeBridge, make_pki, serve, synthetic_key
from tests.harness.canary import CanaryPlanter
from tests.harness.coordinator import require_owner
from tests.harness.rig_guard import LightGuard, RigLock, SignalTrap, state_dir
from tests.harness.recording_proxy import RecordingProxy, make_reader, serve_proxy

_STANDIN_BASE = {"modelid": "HueBridgeUIStandIn", "swversion": "1.0", "manufacturername": "hue-bridge-ui-test"}


@dataclass
class OfflineStage:
    rb: RuleBridge
    w: BridgeWriter
    bridge_id: str = DEV_BRIDGE
    planted: list[str] = field(default_factory=list)

    def begin(self) -> None:
        """Every golden starts at the same bridge clock (Sat 2026-10-31 12:00:00)."""
        self.rb.now = 0.0
        self.rb.changed_at.clear()
        self.rb.ddx_done.clear()
        self.rb.dump["config"]["localtime"] = self.rb.localtime()

    def plant(self, sym: str, stype: str, modelid: str | None = None) -> str:
        sid = self.rb.add_sensor({"name": f"standin {sym}", "type": stype, "uniqueid": f"standin-{sym}-{time.time_ns()}",
                                  **_STANDIN_BASE, **({"modelid": modelid} if modelid else {})})
        self.planted.append(sid)
        return sid

    def fire(self, sid: str, state: Mapping[str, Any]) -> None:
        self.rb.ext_set(sid, state)

    def sleep(self, s: float) -> None:
        self.rb.advance(s)

    def now(self) -> datetime:
        return self.rb.t0 + timedelta(seconds=self.rb.now)

    def cleanup(self) -> list[str]:
        for sid in self.planted:
            self.rb.dump["sensors"].pop(sid, None)
        self.planted.clear()
        return []


@dataclass
class LiveStage:
    w: BridgeWriter
    planter: CanaryPlanter
    bridge_id: str

    def begin(self) -> None:
        return None

    def plant(self, sym: str, stype: str, modelid: str | None = None) -> str:
        return self.planter.create("sensors", {"name": f"hue_bridge_ui standin {sym}", "type": stype,
                                               "uniqueid": f"hue-bridge-ui-standin-{sym}-{time.time_ns() % 10**9}",
                                               **_STANDIN_BASE, **({"modelid": modelid} if modelid else {})})

    def fire(self, sid: str, state: Mapping[str, Any]) -> None:
        self.planter.mutate("sensors", sid, "/state", dict(state))

    def sleep(self, s: float) -> None:
        time.sleep(s)

    def now(self) -> datetime:
        lt = self.w.reader.full()["config"]["localtime"]
        return datetime.strptime(str(lt), "%Y-%m-%dT%H:%M:%S")

    def cleanup(self) -> list[str]:
        return self.planter.cleanup()


@dataclass
class Rig:
    tier: str
    stage: OfflineStage | LiveStage
    backend: HueV1RulesBackend
    w: BridgeWriter
    proxy: RecordingProxy
    tmp: Path
    fb: FakeBridge | None = None
    alerts: list[tuple[str, str, str]] = field(default_factory=list)


def sched_keyfiles(bid: str) -> tuple[Path, ...]:
    """`HUE_BRIDGE_UI_SCHED_KEYFILES_<BID>` = comma-separated `hue_bridge_ui#sched` key files, current generation first."""
    v = os.environ.get(f"HUE_BRIDGE_UI_SCHED_KEYFILES_{bid.upper()}") or ""
    return tuple(Path(x) for x in v.split(",") if x)


def _need(name: str) -> str:
    v = os.environ.get(name)
    if not v:
        pytest.fail(f"--mode acceptance needs env {name}", pytrace=False)
    return str(v)


def offline_rule_bridge(ours: str, foreign: str) -> RuleBridge:
    dump, _ = raw_dump("192.0.2.201", ours, foreign)
    caps: dict[str, dict[str, Any]] = {c: {"total": t, "available": 0} for c, t in FakeBridge._TOTALS.items()}
    caps["rules"]["conditions"] = {"total": 1500, "available": 1076}
    caps["rules"]["actions"] = {"total": 1000, "available": 799}
    dump["_capabilities"] = caps
    return RuleBridge(dump, ours, writable=True)


@pytest.fixture(scope="session")
def crig(request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory, pki_dir: PKI) -> Iterator[Rig]:
    mode = request.config.getoption("--mode")
    tmp = tmp_path_factory.mktemp("p3a")
    if mode == "acceptance":
        bid = (request.config.getoption("--bridge") or DEV_BRIDGE).upper()
        allow = Allowlist.from_env()
        allow.check_test_destructive(bid)
        allow.check_writable(bid)
        spec = dict(x.split("@", 1) for x in _need("HUE_BRIDGE_UI_BRIDGES").split(",") if "@" in x)
        ip = spec.get(bid) or pytest.fail(f"HUE_BRIDGE_UI_BRIDGES has no entry for {bid}", pytrace=False)
        web, canary = Path(_need(f"HUE_BRIDGE_UI_KEYFILE_{bid}")), Path(_need(f"HUE_BRIDGE_UI_CANARY_KEYFILE_{bid}"))
        salt = Path(os.environ["HUE_BRIDGE_UI_TOKEN_SALT_FILE"]).read_bytes().strip() \
            if os.environ.get("HUE_BRIDGE_UI_TOKEN_SALT_FILE") else b""
        # HUE_BRIDGE_UI_BRIDGE_PORT / HUE_BRIDGE_UI_CA: the rig's own kill drills (test_rig_guard.py) point the live
        # branch at a local fake; the allowlist gates above still apply
        port, ca = int(os.environ.get("HUE_BRIDGE_UI_BRIDGE_PORT") or 443), Path(os.environ.get("HUE_BRIDGE_UI_CA") or DEFAULT_CA)
        yield from _rig("live", bid, ip, port, ca, web, canary, salt, tmp, allow, None)
        return
    ours, foreign = synthetic_key(), synthetic_key()
    rb = offline_rule_bridge(ours, foreign)
    (tmp / "web.key").write_text(ours + "\n")
    (tmp / "canary.key").write_text(synthetic_key() + "\n")
    with serve(rb, pki_dir.leaf_cert, pki_dir.leaf_key) as port:
        yield from _rig("offline", DEV_BRIDGE, "127.0.0.1", port, pki_dir.ca, tmp / "web.key", tmp / "canary.key",
                        b"", tmp, Allowlist(frozenset({DEV_BRIDGE}), frozenset({DEV_BRIDGE})), rb)


def _rig(tier: str, bid: str, ip: str, port: int, ca: Path, web: Path, canary: Path, salt: bytes, tmp: Path,
         allow: Allowlist, rb: RuleBridge | None) -> Iterator[Rig]:
    """Crash-safe: journal, receipt store, light pre-state and the canary ledger live in
    a PERSISTENT state dir (live: `rig_guard.state_dir`; offline: under tmp). The preflight finishes
    whatever a killed run left there BEFORE this run writes anything; the exit path (fixture
    teardown, `atexit`, SIGTERM/SIGINT -> KeyboardInterrupt -> teardown) runs the same recovery."""
    require_owner(ip, bid)  # before ANY live writer or recovery can be constructed
    proxy_pki = make_pki(tmp / "proxy-pki", bid)
    keys = {web.read_text().strip(): "web", canary.read_text().strip(): "canary"}
    # v0.2 4A: optional hue_bridge_ui#sched generations, current first (the coordinator stages them)
    sched = sched_keyfiles(bid)
    keys.update({p.read_text().strip(): "sched" for p in sched})
    labels = {hmac8(p.read_text().strip(), salt): "sched" for p in sched}
    log = tmp / "proxy.jsonl"
    def sched_reader() -> ReadOnlyBridgeClient:
        """A proxy's reader that knows the sched generations (labels + cloud app-id aliases): without them an
        ours schedule reads as foreign and the proxy refuses its reap ( preflight)."""
        r = make_reader(ip, bid, web, ca=ca, port=port, salt=salt, labels=labels)
        r.learn_aliases([p.read_text().strip() for p in sched])
        return r

    px = RecordingProxy(bid, ip, port, ca, sched_reader(), keys, log)
    alerts: list[tuple[str, str, str]] = []
    alert = lambda k, b, d: alerts.append((k, b, d))  # noqa: E731
    sdir = state_dir(bid) if tier == "live" else (tmp / "rig-state")
    sdir.mkdir(parents=True, exist_ok=True)
    trap = SignalTrap().install() if tier == "live" else None
    try:
        # held until a fully ok recovery releases it (exit_path), else until the process ends: a
        # failed recovery's retry must still run under the lock
        lock = RigLock(sdir).__enter__()
        # Live exclusion belongs to the supervised coordinator, not a bridge sensor.
        # Loopback crash drills need only their local RigLock; no sensor lease or
        # GET/DELETE reclaim participates in a real rig run.
        fence = None

        def release() -> None:
            lock.release()

        def open_writer(via: tuple[str, int, Path] | None) -> BridgeWriter:
            return BridgeWriter.open(ip, bid, web, journal=sdir / "journal" / "j.jsonl", db=sdir / "state.db",
                                     allowlist=allow, ca_path=ca, port=port, salt=salt, write_via=via,
                                     alert=alert, sched_keys=sched)

        def planter() -> CanaryPlanter | None:
            return None if rb is not None else CanaryPlanter(ip, bid, canary, ca=ca, port=port,
                                                             ledger=sdir / "canary.jsonl", fence=fence)

        def owned() -> str | None:
            """None while this process provably owns the bridge (lease not fenced)."""
            return fence() if fence is not None else None

        # Preflight cleans a previous run through durable coordinator admission.
        # Owning the lock does not prove absent unknown creates never reached Hue;
        # recovery resolves positive matches only and retains unresolved dependencies.
        try:
            with _recovering(trap, propagate=True):  # a signal here stops the run AFTER the cleanup
                # through a fence-only proxy: once the lease is lost no
                # preflight write reaches the bridge. Its own log: it replays a PREVIOUS run's
                # cleanup, which this run's receipt index cannot explain
                pfx = RecordingProxy(bid, ip, port, ca, sched_reader(), keys,
                                     tmp / "preflight-proxy.jsonl", fence=fence)
                with serve_proxy(pfx, proxy_pki.leaf_cert, proxy_pki.leaf_key) as fport:
                    pf = recover(lambda: open_writer(("127.0.0.1", fport, proxy_pki.ca)), sdir, planter, settle=owned)
            if owned() is not None:  # the preflight writes direct: check it ran owned
                raise _Refused(f"rig lease lost during preflight: {owned()}")
            RESULTS["preflight"] = pf.lines
            if not pf.ok:  # one result type: light AND resources, never a prose prefix
                raise _Refused("preflight could not clean what a previous run left: " + "; ".join(pf.failures))
        except BaseException as e:
            # a refused launch leaves nothing on the bridge: its own lease goes
            release()
            if isinstance(e, _Refused):
                pytest.fail(str(e), pytrace=False)
            raise

        def recover_fresh() -> Recovery:
            """One exit recovery through a FRESH proxy server + upstream transport: a retry from `pytest_sessionfinish` or `atexit` runs after the
            run's proxy stopped, so it must never close over that one."""
            px.reopen()  # waits out any forward still in flight first
            # No absence settlement: this process may still have a POST in flight;
            # an ambiguous request remains pending even across later launches.
            with serve_proxy(px, proxy_pki.leaf_cert, proxy_pki.leaf_key) as rport:
                return recover(lambda: open_writer(("127.0.0.1", rport, proxy_pki.ca)), sdir, planter)

        with serve_proxy(px, proxy_pki.leaf_cert, proxy_pki.leaf_key) as pport:
            via = ("127.0.0.1", pport, proxy_pki.ca)
            yield from _run(tier, bid, ip, port, ca, canary, tmp, sdir, rb, px, log, alerts, alert,
                            lambda: open_writer(via), planter, trap, recover_fresh, release)
    finally:
        if trap is not None:
            trap.uninstall()


def _run(tier: str, bid: str, ip: str, port: int, ca: Path, canary: Path, tmp: Path, sdir: Path,
         rb: RuleBridge | None, px: RecordingProxy, log: Path, alerts: list[tuple[str, str, str]], alert: Any,
         open_writer: Any, planter: Any, trap: SignalTrap | None, recover_fresh: Any, release: Any) -> Iterator[Rig]:
    w = open_writer()
    backend = HueV1RulesBackend({bid: w}, alert=alert)
    # the goldens write group 82 and restore light 8 only: safe ONLY while 82 == [8] (the e2e
    # gate). Checked before the rig yields and before any write; fail closed
    try:
        err = group_scope_error(GROUP, w.reader.get_class(f"groups/{GROUP}").get("lights"), LIGHT)
    except Exception as e:  # cannot read the group: cannot prove the scope
        err = f"group {GROUP} unreadable ({type(e).__name__}): refusing to run"
    if err is not None:
        w.close()
        release()  # preflight was clean and this run wrote nothing
        pytest.fail(err, pytrace=False)
    pre = dict(w.reader.get_class(f"lights/{LIGHT}")["state"])
    guard = LightGuard(sdir, LIGHT)
    guard.arm(pre)  # persisted BEFORE the first write of this run
    RESULTS.update({"tier": tier, "proxy_log": str(log), "bridge": bid, "state_dir": str(sdir)})
    done = False

    def exit_path() -> None:
        """Idempotent: the fixture teardown, `pytest_sessionfinish` and `atexit` all run it. `done`
        is set only AFTER a fully ok recovery, so a failed or interrupted one leaves the later
        fallbacks armed; a signal during it is deferred. Each
        attempt opens a fresh proxy/transport, and RigLock is released only by the ok one."""
        nonlocal done
        if done:
            return
        with _recovering(trap, propagate=False):
            try:
                w.close()  # a plan an interrupt left open is closed by the reopen's reconciler below
            except Exception:
                pass
            rec = recover_fresh()
        RESULTS["swept"] = rec.swept
        RESULTS["standins_left"] = rec.standins_left
        RESULTS["light_restored"] = rec.light_wrote
        RESULTS.pop("light_restore_error", None)
        if not rec.light_ok:
            RESULTS["light_restore_error"] = "; ".join(x for x in rec.failures if x.startswith("light"))
        RESULTS["unexplained"] = [ln.as_json() for ln in px.unexplained()]
        RESULTS["proxy_lines"] = len(px.lines)
        if trap is not None and trap.fired:
            RESULTS["signal"] = trap.fired  # an interrupted run is never green
        if rec.ok:  # the lock + lease outlive a failed recovery: its retry still runs under them
            release()  # `done` only after release succeeds: a failed release stays retryable
        done = rec.ok

    atexit.register(exit_path)
    RESULTS["_exit_path"] = exit_path  # pytest_sessionfinish runs it too (an interrupt tears down late)
    try:
        if rb is not None:
            stage: OfflineStage | LiveStage = OfflineStage(rb, w, bid)
        else:
            stage = LiveStage(w, planter(), bid)
        yield Rig(tier, stage, backend, w, px, tmp, rb, alerts)
    finally:
        exit_path()
        if done:  # a failed recovery keeps the atexit fallback armed
            atexit.unregister(exit_path)


def _recovering(trap: SignalTrap | None, *, propagate: bool) -> Any:
    return trap.recovering(propagate=propagate) if trap is not None else nullcontext()


class _Refused(Exception):
    pass


@dataclass
class Recovery:
    """What `recover()` did: every done/consume/archive/abort decision reads THIS, never
    the text of `lines`. `ok` means light 8 is verified at its pre-state AND nothing of ours is left."""
    lines: list[str] = field(default_factory=list)
    failures: list[str] = field(default_factory=list)
    swept: list[str] = field(default_factory=list)
    standins_left: list[str] = field(default_factory=list)
    light_ok: bool = True
    resources_ok: bool = True
    light_wrote: bool = False

    @property
    def ok(self) -> bool:
        return self.light_ok and self.resources_ok

    def fail(self, what: str, *, light: bool) -> None:
        self.failures.append(what)
        self.lines.append(what)
        if light:
            self.light_ok = False
        else:
            self.resources_ok = False


def _settle_unknown(w: BridgeWriter) -> list[str]:
    """Resolve only positive tag matches. Neither an exited client nor absent reads
    establishes that an admitted rule POST cannot still land. Keep the receipt and
    ALL its dependencies until the bridge acknowledges completion or an operator
    supplies a separate positive resolution.
    """
    w.resolve_unknown()
    return []

def recover(open_writer: Any, sdir: Path, planter: Any, settle: Any = None) -> Recovery:
    """Put the bridge back from the persistent state dir, whatever left it (this run's normal exit,
    an interrupt, or a killed earlier run). Order: light 8 from its persisted pre-state FIRST (read
    back), then every install/scene in the store (`reap_partial` + `_sweep`; the writer's reopen
    reconciled any plan still open), then the stand-ins in the canary ledger, then light 8 again:
    a rule removed only now may have moved it. The pre-state file is consumed only after that last
    verified readback AND only when every resource step was clean: a rule left
    behind could still move the light, so the next launch must still hold the original. A crash
    anywhere in here leaves the file for the next launch. On a clean result the journal + store +
    ledger move to `<state dir>/archive/<ns>/` (the next run starts empty)."""
    rec = Recovery()
    guard = LightGuard(sdir, LIGHT)
    w = open_writer()
    p: CanaryPlanter | None = None
    try:
        if guard.armed():
            st, src = guard.load()
            try:
                wrote = restore_light(w, st)
                rec.light_wrote |= wrote
                rec.lines.append(f"light {LIGHT} first restore from {src} ({'write' if wrote else 'already there'})")
            except Exception as e:  # not fatal on its own: the final restore below decides light_ok
                rec.lines.append(f"light first restore from {src} failed: {type(e).__name__}: {e}")
        try:
            # one planter for the whole recovery (its stand-in links first, its stand-ins last), built only
            # AFTER the independent light restore: a planter that cannot start (no canary key, CA, owner)
            # is a FAILED sweep line, never a skipped light restore or sweep
            p = planter()
        except Exception as e:
            rec.swept.append(f"FAILED canary planter: {type(e).__name__}: {e}")
        try:
            # its alerts become sweep lines: a reap that fails says why ( hid it)
            backend = HueV1RulesBackend({w.bridge_id: w},
                                        alert=lambda k, b, d: rec.swept.append(f"alert {k}: {d}"))
            # `settle()` -> None only when nothing can still be writing this store (see _settle_unknown). FIRST, before
            # the stand-in ledger is adopted: a previous process's stand-in POST still in flight
            # lands inside it, so the adoption below sees it, and a create it finds landed is reaped by the same pass
            why = settle() if settle is not None else "no quiescence proof"
            # a stand-in rule/schedule/resourcelink naming one of our resources makes its revert refuse reverse_ref;
            # the stand-in cleanup below runs only after a clean sweep, so those go first (cross-key)
            referrers = _drop_standin_referrers(p)
            rec.swept += referrers
            if any(x.startswith("FAILED") for x in referrers):
                raise _Refused("stand-in adoption/referrer cleanup incomplete; sweep refused")
            if why is None:
                rec.swept += _settle_unknown(w)
            rec.swept += [f"reaped {x}" for x in backend.reap_partial(w.bridge_id)]
            rec.swept += _sweep(w)
        except Exception as e:
            rec.swept.append(f"FAILED sweep: {type(e).__name__}: {e}")
        rec.lines += rec.swept
        for x in rec.swept:
            if x.startswith("FAILED"):
                rec.failures.append(x)
                rec.resources_ok = False
        if p is not None and not rec.resources_ok:
            # a rule of ours left behind may still read a stand-in: deleting it now would free its id
            # for reuse under that rule. Kept, with the ledger, for the next launch
            rec.fail("stand-ins KEPT: resource cleanup incomplete", light=False)
        elif p is not None:
            try:
                rec.lines += [f"stand-in adopted {c}/{i}" for c, i in p.adopt()]
                rec.standins_left += p.cleanup()
            except Exception as e:  # adopt fails closed: the ledger is kept (not archived)
                rec.standins_left.append(f"adopt: {type(e).__name__}: {e}")
            for left in rec.standins_left:
                rec.fail(f"stand-in FAILED {left}", light=False)
        if guard.armed():
            try:
                if rec.resources_ok:
                    rec.lines.append(str(guard.restore(lambda st: restore_light(w, st))))
                else:  # still put it back, but keep the file armed for the next launch
                    st, src = guard.load()
                    rec.light_wrote |= restore_light(w, st)
                    rec.lines.append(f"light {LIGHT} restored from {src}; pre-state KEPT (resources dirty)")
            except Exception as e:
                rec.fail(f"light FAILED restore: {type(e).__name__}: {e}", light=True)
    finally:
        w.close()
    for x in rec.lines:
        print(f"[rig-recover] {x}", file=sys.stderr, flush=True)
    if rec.ok:
        rec.lines.append(_archive(sdir))
    return rec


def _drop_standin_referrers(p: CanaryPlanter | None) -> list[str]:
    """Delete every stand-in reader and resourcelink the ledger holds, before anything else is cleaned
    (`remove_referrers`). A failure is a FAILED sweep line, so the recovery is not clean and the ledger is kept."""
    if p is None:
        return []
    try:
        return [f"deleted stand-in referrer {x}" for x in p.remove_referrers()]
    except Exception as e:  # reported, never hidden
        return [f"FAILED stand-in referrers: {type(e).__name__}: {e}"]


def _fsync_dir(d: Path) -> None:
    fd = os.open(d, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def _archive(sdir: Path) -> str:
    """Move journal + store + ledger to `<state dir>/archive/<ns>/`.
    The store is WAL-mode SQLite: it is checkpointed (TRUNCATE) first, so state.db alone holds every
    committed row, and any -wal/-shm left moves WITH it, sidecars before the db. A busy checkpoint
    archives nothing: the next run reopens the same (fully reverted) store instead."""
    db = sdir / "state.db"
    if db.exists():
        con = sqlite3.connect(str(db))
        try:
            busy = con.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
        finally:
            con.close()
        if busy:
            return "archive SKIPPED: state.db checkpoint busy (store kept in place)"
    archive = sdir / "archive" / str(time.time_ns())
    moved = []
    for name in ("journal", "canary.jsonl", "state.db-wal", "state.db-shm", "state.db"):
        if (sdir / name).exists():
            archive.mkdir(parents=True, exist_ok=True)
            (sdir / name).rename(archive / name)
            moved.append(name)
    if moved:
        _fsync_dir(archive)
        _fsync_dir(sdir)
    return f"archived {moved} -> {archive.name}"


def _sweep(w: BridgeWriter) -> list[str]:
    """Exit path of every run (a red golden included): force-revert every install and every
    golden scene this run's store still holds unreverted, newest first, BEFORE the stand-ins
    they read are deleted. Light 8's own state is put back separately (`restore_light`)."""
    recs = [r for r in (w.store.get(rid) for rid, _, _ in w.store.all_rows()) if r is not None]
    done = {str(r.source_snapshot.get("reverts")) for r in recs if r.source_snapshot.get("reverts")}
    out = []
    live0 = w.reader.full()

    def gone(r: Any) -> bool:
        """Nothing of `r` is left: every op is a landed create, and none of them is live at its id
        with its recorded tag (an earlier sweep's leftover scan deleted them; measured in a TERM drill,
        2026-10-31 23:02: every later force-revert hit target_missing)."""
        return bool(r.ops) and all(landed_create(o) and recorded_tag(o) is not None and not (
            (b := (live0.get(o.addr.cls.value) or {}).get(o.addr.id)) is not None
            and tag_of(Resource(o.addr.cls, o.addr.id, b)) == recorded_tag(o)) for o in r.ops)
    for r in sorted(recs, key=lambda r: r.created_at, reverse=True):
        if r.receipt_id in done or not r.automation_id.startswith(("auto:", "golden:scene")):
            continue
        if r.source_snapshot.get("cleanup_pending") is not True and gone(r):
            out.append(f"gone {r.receipt_id} {r.automation_id}: none of its creates is on the bridge")
            continue
        if r.source_snapshot.get("cleanup_pending") is False:
            continue  # a partial install `reap_partial` already cleaned: nothing of it is left
        if r.source_snapshot.get("cleanup_pending") is True:
            # `reap_partial` could not finish it (an unresolved create may still land and name its
            # sensors): never force-revert it; it stays pending for the next reap
            out.append(f"FAILED {r.receipt_id} {r.automation_id}: cleanup_pending; previous rule POST unresolved; "
                       "dependencies retained, operator recovery required")
            continue
        try:
            w.revert(r.receipt_id, principal="ace", force=True, confirm=f"force {r.receipt_id}")
            out.append(f"reverted {r.receipt_id} {r.automation_id}")
        except Exception as e:  # reported, never hidden
            out.append(f"FAILED {r.receipt_id} {r.automation_id}: {e}")
    # a run killed MID-uninstall leaves a recovered partial revert (the original reads as reverted)
    # with some creates still on the bridge (measured 2026-10-31 in a live run: golden 24's memory sensor):
    # delete every resource that still carries the tag one of our creates recorded, rules first.
    # Identity is the live tag, never the id: a reused id is left alone
    recs = [r for r in (w.store.get(rid) for rid, _, _ in w.store.all_rows()) if r is not None]
    live = w.reader.full()
    left: dict[Address, str] = {}
    for r in recs:
        if r.source_snapshot.get("cleanup_pending") is True:
            continue  # reap_partial's, in its own order (an unknown rule create holds its sensors)
        for o in r.ops:
            t = recorded_tag(o)
            body = (live.get(o.addr.cls.value) or {}).get(o.addr.id) if o.kind is OpKind.create else None
            # every LANDED create, lost_race included (core.receipts.landed_create)
            if body is not None and t is not None and landed_create(o) and \
                    tag_of(Resource(o.addr.cls, o.addr.id, body)) == t:
                left[o.addr.resource] = t
    rule_failed = False
    # our bundle first (it links the rest; a rule it links refuses DEPENDENCY), then rules, then what they read
    for addr in sorted(left, key=lambda a: (a.cls is not Class.resourcelinks, a.cls is not Class.rules, a.id)):
        if rule_failed and addr.cls not in (Class.rules, Class.resourcelinks):
            # a rule of ours is still on the bridge and may read this sensor: deleting it would free
            # its id for reuse under that rule (as `_cleanup` stops)
            out.append(f"FAILED leftover {canonical(addr)}: kept, a leftover rule delete failed")
            continue
        try:
            w.execute(Plan(w.bridge_id, "golden:sweep", (Op(OpKind.delete, addr, expect_tag=left[addr]),)),
                      principal="ace", confirm=f"delete {canonical(addr)}")
            out.append(f"deleted leftover {canonical(addr)}")
        except Exception as e:
            out.append(f"FAILED leftover {canonical(addr)}: {e}")
            rule_failed |= addr.cls in (Class.rules, Class.resourcelinks)
    return out


def pytest_terminal_summary(terminalreporter: Any, exitstatus: int, config: pytest.Config) -> None:
    rows: list[Result] = RESULTS.get("goldens", [])
    if not RESULTS.get("tier"):
        return
    terminalreporter.write_sep("=", f"compiler goldens ({RESULTS.get('tier')})")
    for r in rows:
        terminalreporter.write_line(r.line())
    # the readback timeline: every failed golden, and golden 24 always (its intermittent)
    for r in rows:
        if r.timeline and (not r.ok or r.golden.startswith("24_")):
            terminalreporter.write_line(f"timeline {r.golden}: {json.dumps(r.timeline)}")
    lat = sorted(r.last_fire_to_effect_s for r in rows if r.last_fire_to_effect_s is not None)
    executed = sum(1 for r in rows if r.receipt and r.uninstall_receipt)
    p50 = f"{lat[len(lat) // 2]:.2f}s" if lat else "n/a"
    terminalreporter.write_line(
        f"goldens {sum(r.ok for r in rows)}/{len(rows)} pass; executed {executed}/{len(rows)} "
        f"(installed + fired + uninstalled); effect latency (last fire -> state read back) p50 {p50} max {f'{lat[-1]:.2f}s' if lat else 'n/a'}; "
        f"proxy lines {RESULTS.get('proxy_lines', '?')}; "
        f"{len(RESULTS.get('unexplained') or []) if 'unexplained' in RESULTS else '?'} unexplained; "
        f"standins_left {RESULTS.get('standins_left', [])}; swept {len(RESULTS.get('swept') or [])}; "
        f"light8_restored_at_exit {RESULTS.get('light_restored')}; "
        f"tier={RESULTS.get('tier')}")
    for d in teardown_dirt(RESULTS):
        terminalreporter.write_line(f"TEARDOWN DIRTY: {d}")
    if RESULTS.get("unexplained"):
        terminalreporter.write_line("unexplained: " + json.dumps(RESULTS["unexplained"])[:2000])


def teardown_dirt(results: Mapping[str, Any]) -> list[str]:
    """Every way the rig's exit path can leave the bridge dirty: a FAILED
    sweep entry, a stand-in the planter could not delete, a light restore that failed."""
    out = [f"sweep: {x}" for x in results.get("swept") or [] if str(x).startswith("FAILED")]
    out += [f"stand-in left: {x}" for x in results.get("standins_left") or []]
    if results.get("light_restore_error"):
        out.append(f"light restore: {results['light_restore_error']}")
    return out


def pytest_sessionfinish(session: pytest.Session, exitstatus: int) -> None:
    ep = RESULTS.get("_exit_path")
    if ep is not None:
        ep()  # idempotent; on an interrupt this hook runs before the session fixture's teardown
    if session.config.getoption("--mode") == "acceptance" and RESULTS.get("tier"):
        rows: list[Result] = RESULTS.get("goldens", [])
        dirt = teardown_dirt(RESULTS)
        if dirt:
            print("\ncompiler goldens teardown left the bridge dirty:\n  " + "\n  ".join(dirt), file=sys.stderr)
        # the coordinator's `c2_switch_conflict` / `c3_motion_periods` rows: that file alone, graded on its own pass
        # (no golden runs)
        files = {Path(str(i.fspath)).name for i in getattr(session, "items", [])}
        own = {"test_c2_switch_conflict.py": ("c2", "c2_switch_conflict"),
               "test_c3_motion_periods_live.py": ("c3", "c3_motion_periods")}
        key, sel = own.get(next(iter(files)), ("", "")) if len(files) == 1 else ("", "")
        c2 = bool(key)
        # the coordinator's adoption restore runs no golden: graded on the exit path alone
        goldens_ok = os.environ.get("HUE_BRIDGE_UI_RIG_RESTORE_ONLY") == "1" or (
            len(rows) == GOLDEN_COUNT and all(r.ok for r in rows)
            and {r.golden for r in rows} == {g["_file"].removesuffix(".json") for g in load_goldens()})
        if c2:
            goldens_ok = (RESULTS.get(key) or {}).get("passed") is True and not rows
        if dirt or RESULTS.get("unexplained") or RESULTS.get("signal") or not goldens_ok:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
        elif c2 and os.environ.get("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD") and os.environ.get("HUE_BRIDGE_UI_RIG_RESTORE_ONLY") != "1" \
                and exitstatus == 0:
            record = Path(os.environ["HUE_BRIDGE_UI_RIG_COMPLETION_RECORD"])
            record.write_text(json.dumps({"run": os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN"), "tier": RESULTS.get("tier"),
                                          "selection": sel, "passed": True, "restored": True,
                                          **{k: v for k, v in (RESULTS.get(key) or {}).items() if k != "passed"}}))
            os.chmod(record, 0o600)
        elif os.environ.get("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD") and os.environ.get("HUE_BRIDGE_UI_RIG_RESTORE_ONLY") != "1" \
                and exitstatus == 0:
            # the coordinator's proof that the live suite ran to completion: written only
            # here, after the exit path, with the tier and the golden count this session actually produced
            record = Path(os.environ["HUE_BRIDGE_UI_RIG_COMPLETION_RECORD"])
            record.write_text(json.dumps({"run": os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN"), "tier": RESULTS.get("tier"),
                                          "goldens": len(rows), "passed": sum(r.ok for r in rows),
                                          "golden_ids": sorted({r.golden for r in rows})}))
            os.chmod(record, 0o600)
