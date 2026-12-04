"""schedule live on Middle (4A "E2E", "Rotation drill", "Negative"). LIVE only
(`--mode acceptance`, through the rig coordinator row `p4a_schedules`); skipped offline.

Every install is a Hue Bridge UI automation compiled from source and installed/uninstalled through `HueV1RulesBackend`
-> `BridgeWriter` -> recording proxy. Each clock trigger has its OWN clock sensor, so a fire is that sensor's
`state.lastupdated` (bridge UTC, 1 s) moving; each program's rule writes its own virtual (`@v`), so the rule's
effect is observable without touching anything shared. F2 alone drives group 82 (light 8 only) and is timed
off the `/eventstream` `creationtime` of light 8 turning on. Due times come from the bridge clock read right
before each install, >= LEAD_S ahead (no minute-boundary race). A timing gate is 3/3 rounds.

Needs the coordinator to stage two `hue_bridge_ui#sched` generations (`--sched-key g1 --sched-key g2`, current first):
`HUE_BRIDGE_UI_SCHED_KEYFILES_<BID>`. The canary key renames/rewrites a canary schedule for the ownership negatives.

Summary line: `F1..F5 3/3 within tolerance; jitter spread ok, control flat; rotation ok; 0 non-permitted; byte-equal`
(each clause printed with its measured numbers; a clause that is not met prints what was measured instead).
"""

from __future__ import annotations

import json
import os
import threading
import time
from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.backend import CompileError, Reason
from hue_bridge_ui.core.address import Class, key_token, parse
from hue_bridge_ui.core.ownership import Ownership, classify
from hue_bridge_ui.core.receipts import OpKind, Receipt
from hue_bridge_ui.core.refs import KEY_SHAPE
from hue_bridge_ui.core.tag import place_tag, tag_for
from hue_bridge_ui.model.automation import (
    WEEKDAY_BITS, At, Automation, Behavior, Every, On, SetGroup, SetVirtual, Virtual,
)
from hue_bridge_ui.writer.errors import WriteFailed, WriteRefused
from hue_bridge_ui.writer.writer import Op, Plan
from tests.compiler.conftest import LiveStage, Rig, crig, sched_keyfiles  # noqa: F401  (crig: rig + recovery)
from tests.compiler.harness import GROUP, LIGHT, RESULTS as CRESULTS, _light, restore_light
from tests.e2e.rig import P4A_CHECKS
from tests.harness.canary import CANARY_KEY_SLOT, CanaryError, CanaryPlanter

LT = "%Y-%m-%dT%H:%M:%S"
LEAD_S = 90
ROUNDS = 3
TOL_S = 2  # the timing tolerance
JITTER_S = 30
JITTER_GATE_S = 32  # [due - 32, due + 32]: two-sided (measured on the f5_jitter probes)
SPREAD_MIN_S = 8
F5_STAGGER_S = 7  # each F5 trial its own due second (run 2 of the probes: one shared second = one draw)
PACE_S = 0.15
pytestmark = pytest.mark.skipif("config.getoption('--mode') != 'acceptance'",
                                reason="schedule live runs on Middle only (coordinator)")


def _results() -> dict[str, Any]:
    out: dict[str, Any] = CRESULTS.setdefault("p4a", {"checks": {}, "lines": []})
    return out


def _check(name: str, ok: bool, line: str) -> None:
    assert name in P4A_CHECKS, name
    _results()["checks"][name] = ok
    _results()["lines"].append(f"{'OK ' if ok else 'BAD'} {name}: {line}")
    print(f"\nP4A {name} {'ok' if ok else 'NOT MET'}: {line}", flush=True)


def _evidence(name: str, data: Any) -> None:
    rec = os.environ.get("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD")
    d = Path(rec).parent / "p4a" if rec else Path(str(CRESULTS.get("state_dir") or "/tmp")) / "p4a"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    text = json.dumps({"pid": os.getpid(), **data}, indent=1, sort_keys=True, default=str)
    if KEY_SHAPE.search(text):
        raise AssertionError(f"{name}: key-shaped string in evidence, not written")
    (d / f"{name}.json").write_text(text + "\n")


def _p(text: object) -> datetime:
    return datetime.strptime(str(text)[:19], LT)


class Clock:
    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.lock = threading.Lock()
        cfg = self.get("config")
        self.utc_minus_local = _p(cfg["UTC"]) - _p(cfg["localtime"])

    def get(self, path: str) -> Any:
        with self.lock:
            time.sleep(PACE_S)
            return self.rig.w.reader.get_class(path)

    def local(self) -> datetime:
        return _p(self.get("config")["localtime"])

    def utc(self) -> datetime:
        return _p(self.get("config")["UTC"])


class LightEvents:
    """`/eventstream` frames for light 8: `(creationtime UTC, on)`; the timing observable for F2."""

    def __init__(self, rig: Rig) -> None:
        self.rig, self.events, self.errors = rig, [], []  # type: ignore[var-annotated]
        self.stop = threading.Event()
        self.t = threading.Thread(target=self._run, daemon=True)

    def _run(self) -> None:
        while not self.stop.is_set():
            try:
                with self.rig.w.reader.eventstream(read_timeout=30) as lines:
                    for line in lines:
                        if self.stop.is_set():
                            return
                        if not line.startswith("data:"):
                            continue
                        for ev in json.loads(line[5:]):
                            for item in ev.get("data") or []:
                                if item.get("id_v1") == f"/lights/{LIGHT}" and "on" in item:
                                    self.events.append((_p(ev["creationtime"].rstrip("Z")), bool(item["on"]["on"])))
            except Exception as e:  # a reconnect gap is recorded, never fatal
                self.errors.append(f"{type(e).__name__}: {e}")
                time.sleep(1)

    def __enter__(self) -> LightEvents:
        self.t.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop.set()


@pytest.fixture(scope="module")
def clk(crig: Rig) -> Iterator[Clock]:  # noqa: F811
    assert crig.tier == "live", "the schedule live run is live-only"
    assert key_token(crig.w.sched_token) is not None, "the coordinator staged no hue_bridge_ui#sched generation"
    _results()
    full = crig.w.reader.full()
    CRESULTS["p4a_pre_ids"] = {c: sorted(full[c]) for c in ("rules", "sensors", "schedules", "scenes", "resourcelinks")}
    yield Clock(crig)


class Prog:
    """One installed clock automation: its receipt, clock sensor, schedule, virtual sensor and due time."""

    def __init__(self, key: str, trig: Any, receipt: Receipt, due_local: datetime | None, clock: str, sched: str,
                 virtual: str, installed_utc: datetime, lu0: Any) -> None:
        self.key, self.trig, self.receipt, self.due_local = key, trig, receipt, due_local
        self.clock, self.sched, self.virtual, self.installed_utc, self.lu0 = clock, sched, virtual, installed_utc, lu0
        self.fires: list[datetime] = []
        self.removed = False


def _install(rig: Rig, clk: Clock, key: str, make: Any, *, light: bool = False) -> Prog:
    """`make(due_local)` -> the clock trigger; due = bridge local now + LEAD_S, read right before the install."""
    now = clk.local()
    due = (now + timedelta(seconds=LEAD_S)).replace(microsecond=0)
    trig = make(due)
    act = SetGroup(GROUP, on=True, bri=150, transitiontime=0) if light else SetVirtual("@v", 1)
    a = Automation(f"p4a-{key}"[:32], f"P4A {key}"[:16], (Behavior(trig, (act,)),), virtuals=(Virtual("v"),))
    be = rig.backend
    for attempt in range(3):
        plan = be.compile(a, be.view(rig.w.bridge_id))
        try:
            r = be.install(plan)
            break
        except CompileError as e:
            # the bridge's dead foreign rules (9/10/68/69/77/78, status resourcedeleted) name /sensors/48; its id
            # cursor hands 48 out once in a while. The product refuses and deletes it
            # (ID_POISONED); the cursor has moved on, so the next create gets a fresh id (measured: 48 -> 49)
            if e.reason is not Reason.ID_POISONED or attempt == 2:
                raise
            _results().setdefault("id_poisoned_retries", []).append(f"{key}: {e.detail}")
    created = {o.addr.cls: o.addr.id for o in r.ops if o.kind is OpKind.create}
    sensors = [o for o in r.ops if o.kind is OpKind.create and o.addr.cls is Class.sensors]
    roles = plan.memory
    clock = next(o.addr.id for o, op in zip(sensors, [x for x in plan.ops if x.addr.cls is Class.sensors])
                 if roles.get(op.addr.id.removeprefix("$ref:"), "").startswith("clock"))
    virtual = next(o.addr.id for o, op in zip(sensors, [x for x in plan.ops if x.addr.cls is Class.sensors])
                   if roles.get(op.addr.id.removeprefix("$ref:"), "").startswith("virtual"))
    lu0 = clk.get(f"sensors/{clock}")["state"].get("lastupdated")
    due_l = due if not isinstance(trig, Every) else None
    return Prog(key, trig, r, due_l, clock, created[Class.schedules], virtual, clk.utc(), lu0)


def _uninstall(rig: Rig, p: Prog) -> None:
    if not p.removed:
        rig.backend.uninstall(rig.w.store.get(p.receipt.receipt_id) or p.receipt)
        p.removed = True


def _watch(clk: Clock, progs: list[Prog], until_utc: datetime) -> None:
    while clk.utc() < until_utc:
        for p in progs:
            if p.removed:
                continue
            lu = clk.get(f"sensors/{p.clock}")["state"].get("lastupdated")
            if lu not in (None, "none", p.lu0) and (not p.fires or p.fires[-1] != _p(lu)):
                p.fires.append(_p(lu))
        time.sleep(1.0)


def _off(p: Prog, clk: Clock) -> list[float]:
    assert p.due_local is not None
    due = p.due_local + clk.utc_minus_local
    return [(f - due).total_seconds() for f in p.fires]


def _light_off(rig: Rig) -> None:
    """Light 8 off with its own bri/colour kept (`restore_light` wants a FULL pre-state: a bare `{on: false}`
    never matches a real light's signature)."""
    restore_light(rig.w, {**_light(rig.w), "on": False})


def _round(rig: Rig, clk: Clock, n: int) -> dict[str, Any]:
    today = clk.local().weekday()
    days = list(WEEKDAY_BITS)  # mon..sun, the order of datetime.weekday()
    day, other = days[today], days[(today + 3) % 7]
    progs: list[Prog] = []
    rec: dict[str, Any] = {"round": n}

    def inst(key: str, make: Any, *, light: bool = False) -> Prog:
        """Each install joins `progs` the moment it lands, so a later failure in the round still uninstalls it
        (a round-2 refusal left the round's 14 installs to the exit-path sweep)."""
        p = _install(rig, clk, key, make, light=light)
        progs.append(p)
        return p

    _light_off(rig)
    with LightEvents(rig) as ev:
        try:
            # R-forms last: their repeats start at their own POST, so no install after them can blur two fires
            f2 = inst(f"f2-{n}", lambda d: On(d.strftime(LT)), light=True)
            f1 = inst(f"f1t-{n}", lambda d: At(d.strftime("%H:%M:%S"), (day,)))
            f1x = inst(f"f1x-{n}", lambda d: At(d.strftime("%H:%M:%S"), (other,)))
            f5 = [inst(f"f5{i}-{n}", lambda d, i=i: At((d + timedelta(seconds=F5_STAGGER_S * i))
                                                         .strftime("%H:%M:%S"), random_s=JITTER_S))
                  for i in range(5)]
            for i, p in enumerate(f5):
                assert p.due_local is not None
                p.due_local += timedelta(seconds=F5_STAGGER_S * i)
            ctl = [inst(f"c{i}-{n}", lambda d, i=i: At((d + timedelta(seconds=F5_STAGGER_S * i)).strftime("%H:%M:%S")))
                   for i in range(5)]
            for i, p in enumerate(ctl):
                assert p.due_local is not None
                p.due_local += timedelta(seconds=F5_STAGGER_S * i)
            f3 = inst(f"f3-{n}", lambda d: Every(60))
            f4 = inst(f"f4-{n}", lambda d: Every(60, times=2))
            rec["readback_localtime_f5"] = [clk.get(f"schedules/{p.sched}")["localtime"] for p in f5]
            # F3: >= 2 fires in 150 s of its starttime, then uninstall; F4 to 210 s; the rest to the last due + 40 s
            f3_start = _p(clk.get(f"schedules/{f3.sched}").get("starttime") or f3.installed_utc)
            f4_start = _p(clk.get(f"schedules/{f4.sched}").get("starttime") or f4.installed_utc)
            _watch(clk, progs, f3_start + timedelta(seconds=150))
            f3_fires_150 = len(f3.fires)
            _uninstall(rig, f3)
            rec["f3"] = {"fires_in_150s": f3_fires_150, "fires_utc": [str(x) for x in f3.fires],
                         "schedule_after_uninstall": _absent(clk, f3.sched)}
            last_due = max(p.due_local for p in progs if p.due_local is not None) + clk.utc_minus_local
            _watch(clk, progs, max(f4_start + timedelta(seconds=120 + 90), last_due + timedelta(seconds=JITTER_GATE_S + 8),
                                   f3_start + timedelta(seconds=150 + 90)))
            rec["f3"]["absent_90s_later"] = _absent(clk, f3.sched)
            f2_due = f2.due_local + clk.utc_minus_local  # type: ignore[operator]
            on_events = [t for t, on in ev.events if on]
            rec["f2"] = {"fire_offsets_s": _off(f2, clk), "light_on_creationtime": [str(t) for t in on_events],
                         "light_on_offset_s": [(t - f2_due).total_seconds() for t in on_events],
                         "status_after": clk.get(f"schedules/{f2.sched}")["status"], "sse_errors": ev.errors}
            rec["f1_today"] = {"fire_offsets_s": _off(f1, clk),
                               "virtual_lastupdated": clk.get(f"sensors/{f1.virtual}")["state"]["lastupdated"]}
            rec["f1_excluded"] = {"fires": [str(x) for x in f1x.fires], "lastupdated_initial": f1x.lu0,
                                  "lastupdated_after": clk.get(f"sensors/{f1x.clock}")["state"]["lastupdated"]}
            rec["f4"] = {"fire_offsets_from_starttime_s": [(f - f4_start).total_seconds() for f in f4.fires],
                         "status_after": clk.get(f"schedules/{f4.sched}")["status"]}
            rec["f5_offsets_s"] = [_off(p, clk) for p in f5]
            rec["control_offsets_s"] = [_off(p, clk) for p in ctl]
        finally:
            for p in progs:
                try:
                    _uninstall(rig, p)
                except Exception as e:  # the rig's exit path reaps whatever is left (cleanup_pending / sweep)
                    rec.setdefault("uninstall_errors", []).append(f"{p.key}: {type(e).__name__}: {e}")
            _light_off(rig)
    _evidence(f"round{n}", rec)
    return rec


def _absent(clk: Clock, sid: str) -> bool:
    try:
        clk.get(f"schedules/{sid}")
    except Exception as e:
        return '"type": 3' in str(e)
    return False


def _within(xs: list[float], lo: float, hi: float) -> bool:
    return bool(xs) and all(lo <= x <= hi for x in xs)


def test_forms_three_rounds(crig: Rig, clk: Clock) -> None:  # noqa: F811
    rounds = [_round(crig, clk, n) for n in range(1, ROUNDS + 1)]
    f2 = [len(r["f2"]["fire_offsets_s"]) == 1 and _within(r["f2"]["fire_offsets_s"], -TOL_S, TOL_S)
          and _within(r["f2"]["light_on_offset_s"][:1], -1, TOL_S) and r["f2"]["status_after"] == "disabled"
          for r in rounds]
    _check("F2", all(f2), f"{sum(f2)}/{ROUNDS}; fire offsets {[r['f2']['fire_offsets_s'] for r in rounds]}, "
                          f"light on {[r['f2']['light_on_offset_s'][:1] for r in rounds]}")
    f1 = [len(r["f1_today"]["fire_offsets_s"]) == 1 and _within(r["f1_today"]["fire_offsets_s"], -TOL_S, TOL_S)
          for r in rounds]
    _check("F1", all(f1), f"{sum(f1)}/{ROUNDS}; offsets {[r['f1_today']['fire_offsets_s'] for r in rounds]}")
    f1x = [not r["f1_excluded"]["fires"] and r["f1_excluded"]["lastupdated_after"] == r["f1_excluded"]["lastupdated_initial"]
           for r in rounds]
    _check("F1_excluded", all(f1x) and all(f1), f"{sum(f1x)}/{ROUNDS} flat (positive control fired {sum(f1)}/{ROUNDS})")
    f3 = [r["f3"]["fires_in_150s"] >= 2 and r["f3"]["schedule_after_uninstall"] and r["f3"]["absent_90s_later"]
          for r in rounds]
    _check("F3", all(f3), f"{sum(f3)}/{ROUNDS}; fires in 150 s {[r['f3']['fires_in_150s'] for r in rounds]}")
    f4 = [len(r["f4"]["fire_offsets_from_starttime_s"]) == 2
          and all(abs(o - want) <= TOL_S for o, want in zip(r["f4"]["fire_offsets_from_starttime_s"], (60, 120)))
          and r["f4"]["status_after"] == "disabled" for r in rounds]
    _check("F4", all(f4), f"{sum(f4)}/{ROUNDS}; offsets {[r['f4']['fire_offsets_from_starttime_s'] for r in rounds]}")
    f5 = []
    for r in rounds:
        offs = [x for o in r["f5_offsets_s"] for x in o]
        ok = (all(lt.endswith(f"A00:00:{JITTER_S:02d}") for lt in r["readback_localtime_f5"])
              and all(len(o) == 1 for o in r["f5_offsets_s"]) and _within(offs, -JITTER_GATE_S, JITTER_GATE_S)
              and max(offs) - min(offs) >= SPREAD_MIN_S)
        f5.append(ok)
    _check("F5", all(f5), f"{sum(f5)}/{ROUNDS}; offsets {[r['f5_offsets_s'] for r in rounds]}")
    ctl = []
    for r in rounds:
        offs = [x for o in r["control_offsets_s"] for x in o]
        ctl.append(all(len(o) == 1 for o in r["control_offsets_s"]) and bool(offs) and max(offs) - min(offs) <= TOL_S)
    _check("F5_control", all(ctl), f"{sum(ctl)}/{ROUNDS} flat; offsets {[r['control_offsets_s'] for r in rounds]}")


def test_rotation_drill(crig: Rig, clk: Clock) -> None:  # noqa: F811
    """g1 -> g2 on an F3 install; second schedule left on g1 refuses removal; `schedule_key_stale` with the
    current generation g2; `schedule_key_missing` for a current generation absent from the whitelist. The
    whitelist removal of g1 itself is the Hue account's (the bridge refuses it locally): requested here and
    verified by readback only when it has been done."""
    import sys
    sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "scripts"))
    import rekey_schedules  # type: ignore[import-not-found]

    files = sched_keyfiles(crig.w.bridge_id)
    assert len(files) == 2, "the drill needs two staged hue_bridge_ui#sched generations"
    g1, g2 = (key_token(crig.w.reader.generation(f.read_text().strip())) for f in files)
    assert g1 is not None and g2 is not None
    out: list[str] = []
    progs: list[Prog] = []
    rec: dict[str, Any] = {}
    try:
        a = _install(crig, clk, "rot-a", lambda d: Every(60))
        progs.append(a)
        rc = rekey_schedules.rekey(crig.w, g1[1], g2[1], apply=True, out=out)
        on_g2 = clk.get(f"schedules/{a.sched}")["command"]["address"].startswith(f"/api/key:sched@{g2[1]}/")
        b = _install(crig, clk, "rot-b", lambda d: Every(60))  # installed on the current generation g1
        progs.append(b)
        refused = rekey_schedules.verify_removed(crig.w, g1[1], g2[1], out) == 1 and any("still on" in x for x in out)
        start = _p(clk.get(f"schedules/{a.sched}").get("starttime") or a.installed_utc)
        _watch(clk, [a], start + timedelta(seconds=75))
        fired = bool(a.fires)
        saved = crig.w.sched_token
        try:
            crig.w.sched_token = f"key:sched@{g2[1]}"  # the rotated current generation
            stale = sorted({x.kind for x in crig.backend.check_schedules(crig.w.bridge_id)})
            crig.w.sched_token = "key:sched@00000000"  # a current generation the whitelist does not hold
            missing = sorted({x.kind for x in crig.backend.check_schedules(crig.w.bridge_id)})
        finally:
            crig.w.sched_token = saved
        removed = rekey_schedules.verify_removed(crig.w, g1[1], g2[1], [])  # 0 only once the operator removed g1
        rec = {"rekey_rc": rc, "rekey_out": out, "on_g2": on_g2, "removal_refused_while_on_g1": refused,
               "fired_on_g2": fired, "fires": [str(x) for x in a.fires], "stale_kinds": stale,
               "missing_kinds": missing, "g1_removal_verified": removed == 0}
    finally:
        for p in progs:
            try:
                _uninstall(crig, p)
            except Exception as e:
                rec.setdefault("uninstall_errors", []).append(f"{p.key}: {type(e).__name__}: {e}")
    _evidence("rotation", rec)
    _check("rotation", rec["rekey_rc"] == 0 and rec["on_g2"] and rec["removal_refused_while_on_g1"]
           and rec["fired_on_g2"] and "schedule_key_stale" in rec["stale_kinds"]
           and "schedule_key_missing" in rec["missing_kinds"],
           f"rekey rc {rec['rekey_rc']}, on @g2 {rec['on_g2']}, fired {rec['fired_on_g2']}, removal refused while on "
           f"@g1 {rec['removal_refused_while_on_g1']}, stale {rec['stale_kinds']}, missing {rec['missing_kinds']}, "
           f"g1 removal verified {rec['g1_removal_verified']} (account-page removal is the operator's)")


def test_negatives(crig: Rig, clk: Clock) -> None:  # noqa: F811
    """A canary schedule renamed to our tag -> `recovered_claim`, our write to it refused, nothing sent. (The other
    two 4A negatives, our command rewritten to a foreign key -> `foreign` + conflict and CAPACITY by the bridge
    number, are offline in tests/schedules/test_units.py: the canary planter writes only resources it created.)"""
    assert isinstance(crig.stage, LiveStage)
    planter: CanaryPlanter = crig.stage.planter
    rec: dict[str, Any] = {}
    made: list[tuple[str, str]] = []
    tag = tag_for("p4a-neg", 0)
    try:
        s = planter.create("sensors", {"name": "hue_bridge_ui p4a neg", "type": "CLIPGenericStatus", "uniqueid": "hue-bridge-ui-p4a-neg",
                                       "modelid": "HueBridgeUIStandIn", "swversion": "1.0", "manufacturername": "hue-bridge-ui-test",
                                       "recycle": False, "state": {"status": 0}})
        made.append(("sensors", s))
        sch = planter.create("schedules", {"name": "hue_bridge_ui p4a neg", "description": "hue_bridge_ui p4a neg",
                                           "command": {"address": f"{CANARY_KEY_SLOT}/sensors/{s}/state", "method": "PUT",
                                                       "body": {"status": 1}},
                                           "localtime": "R/PT01:00:00", "status": "disabled",
                                           "recycle": False})
        made.append(("schedules", sch))
        planter.mutate("schedules", sch, "", {"name": str(place_tag(Class.schedules, "hue_bridge_ui p4a neg", tag))})
        view = crig.backend.view(crig.w.bridge_id)
        own = classify(view.resources[(Class.schedules, sch)], view.ctx()).ownership
        n = len(crig.proxy.lines)
        try:
            crig.w.execute(Plan(crig.w.bridge_id, "neg", (Op(OpKind.modify, parse(f"/schedules/{sch}"),
                                                             {"status": "enabled"}, expect_tag=tag),)), principal="ace")
            refused = False
        except (WriteRefused, WriteFailed) as e:
            refused = True
            rec["refusal"] = str(e)[:200]
        rec["renamed"] = {"ownership": own.value, "write_refused": refused, "proxy_lines_added": len(crig.proxy.lines) - n}
    finally:
        for cls, rid in reversed(made):
            try:
                planter.remove(cls, rid)
            except (CanaryError, Exception) as e:
                rec.setdefault("cleanup", []).append(f"{cls}/{rid}: {e}")
    _evidence("negatives", rec)
    _check("negatives", rec.get("renamed") == {"ownership": Ownership.recovered_claim.value, "write_refused": True,
                                               "proxy_lines_added": 0} and not rec.get("cleanup"),
           json.dumps(rec, sort_keys=True))


def test_zz_byte_equal(crig: Rig, clk: Clock) -> None:  # noqa: F811
    """Every resource this file created is gone (ids per class equal before/after) and the proxy saw 0 non-permitted
    Hue Bridge UI lines. The rig's exit path then sweeps and reports `teardown_dirt` (graded in the session hook)."""
    pre = CRESULTS.get("p4a_pre_ids") or {}
    full = crig.w.reader.full()
    post = {c: sorted(full[c]) for c in ("rules", "sensors", "schedules", "scenes", "resourcelinks")}
    diff = {c: sorted(set(post[c]) ^ set(pre.get(c, []))) for c in post if set(post[c]) != set(pre.get(c, []))}
    bad = [ln.as_json() for ln in crig.proxy.unexplained()]
    _evidence("byte_equal", {"pre": pre, "post": post, "diff": diff, "non_permitted": bad})
    _check("byte_equal", not diff and not bad, f"id-set diff {diff or 'none'}; non-permitted {len(bad)}")
