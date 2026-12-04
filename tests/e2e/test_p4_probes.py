"""Bridge probes on Middle. LIVE only (`--mode acceptance`, run through the
rig coordinator, `tests/harness/coordinator.py`); skipped offline.

Every resource a probe creates is a stand-in made by `hue_bridge_ui#canary` through `CanaryPlanter` (ledgered by nonce,
deleted in `finally` and by the rig's recovery), plus ONE Hue Bridge UI (web key) CLIP sensor for the cross-key link,
created and reverted through `BridgeWriter` behind the recording proxy. Nothing foreign or shared is written; the
only light referenced is the test light 8, as a member of two throwaway canary scenes (no state write).

Questions answered, one raw JSON file each under `<run dir>/schedule-probes/`:

  f2_oneshot            F2 `YYYY-MM-DDThh:mm:ss`, autodelete:false: post-fire `status`, `starttime`, fire offset
  f1_w127               F1 `W127/Thh:mm:ss`: `starttime` before / after the fire
  f4_r03                F4 `R03/PT00:01:00`: fire count, post-final `status`/`starttime`, no 4th fire
  f5_jitter             F5 `W127/Thh:mm:ssA00:00:30` x5: readback `localtime`, offset of each fire from due
  removed_key_schedule  a schedule commanding as a username absent from the whitelist: status, fires?
  whitelist_delete      does the bridge answer a local `DELETE /config/whitelist/<u>` (u provably absent)?
  rlink_cap             a link with 64 entries, then 65
  rlink_dangling        a linked rule deleted: entry dropped or dangling
  rlink_crosskey        a canary link naming a Hue Bridge UI-created sensor
  rlink_cascade         a canary bundle deleted: its unshared recycle:true scene GC'd, the shared one kept
  resourcedeleted       a canary sensor read by a canary rule deleted: the rule's status and the delay
  byte_equal            every resource the run created is gone; id sets per class before/after (advisory)

Timing is the bridge's own: a fire is the clock sensor's `lastupdated` (UTC, 1 s resolution) moving; due times
are bridge-local and converted with the bridge's own `config.UTC - config.localtime`.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import string
import threading
import time
from collections.abc import Callable, Iterator
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.bridge.client import KEY_SHAPE
from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.writer.writer import Op, Plan
from tests.compiler.conftest import LiveStage, Rig, crig  # noqa: F401  (crig: the compiler rig, its preflight and recovery)
from tests.compiler.harness import RESULTS as CRESULTS
from tests.e2e.rig import P4_PROBES
from tests.harness.canary import CANARY_KEY_SLOT, CanaryError, CanaryPlanter, CanaryRefused

LIGHT = "8"  # the test light: only ever a member of a canary scene here, never written
LT = "%Y-%m-%dT%H:%M:%S"
BASE = {"modelid": "HueBridgeUIStandIn", "swversion": "1.0", "manufacturername": "hue-bridge-ui-test", "recycle": False}
F5_STAGGER_S = 37  # F5 trials: distinct due seconds, never inside another's 30 s window
LEAD_S = 90  # every schedule is due >= 90 s after install (no minute-boundary race)
PACE_S = 0.15  # the bridge answers 429 to bursts (measured 2026-10-26)
PROBE_CLASSES = ("lights", "groups", "scenes", "rules", "schedules", "sensors", "resourcelinks")

pytestmark = pytest.mark.skipif("config.getoption('--mode') != 'acceptance'",
                                reason="the bridge probes run live on Middle only (coordinator)")


def _results() -> dict[str, bool]:
    out: dict[str, bool] = CRESULTS.setdefault("p4", {})
    return out


def _evidence_dir() -> Path:
    rec = os.environ.get("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD")
    d = Path(rec).parent / "schedule-probes" if rec else Path(str(CRESULTS.get("state_dir") or "/tmp")) / "schedule-probes"
    d.mkdir(parents=True, exist_ok=True, mode=0o700)
    return d


def write_evidence(name: str, data: dict[str, Any]) -> None:
    """One file per probe. Bodies are read through the tokenising client; refuse to write a key-shaped string."""
    text = json.dumps({"probe": name, "pid": os.getpid(), **data}, indent=1, sort_keys=True, default=str)
    if KEY_SHAPE.search(text):
        raise AssertionError(f"{name}: key-shaped string in evidence, not written")
    (_evidence_dir() / f"{name}.json").write_text(text + "\n")
    print(f"\nP4-PROBE {name} {json.dumps(json.loads(text), sort_keys=True)}", flush=True)


class Bridge:
    """Serialised reads (the poller thread and the test share one tokenising client) + the bridge clock."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.lock = threading.Lock()
        cfg = self.get("config")
        self.utc_minus_local = _parse(cfg["UTC"]) - _parse(cfg["localtime"])

    def get(self, path: str) -> Any:
        with self.lock:
            return self.rig.w.reader.get_class(path)

    def full(self) -> dict[str, Any]:
        with self.lock:
            return self.rig.w.reader.full()

    def local_now(self) -> datetime:
        return _parse(self.get("config")["localtime"])

    def to_utc(self, local: datetime) -> datetime:
        return local + self.utc_minus_local


def _parse(text: str) -> datetime:
    return datetime.strptime(str(text)[:19], LT)


@pytest.fixture(scope="module")
def br(crig: Rig) -> Iterator[Bridge]:  # noqa: F811
    assert crig.tier == "live", "the bridge probes are live-only"
    b = Bridge(crig)
    pre = b.full()
    CRESULTS["p4_pre_ids"] = {c: sorted(pre[c]) for c in PROBE_CLASSES}
    CRESULTS["p4_created"] = []
    _results()  # the session hook grades this run from here on, whatever fails later
    yield b


@pytest.fixture(scope="module")
def planter(crig: Rig) -> CanaryPlanter:  # noqa: F811
    assert isinstance(crig.stage, LiveStage), "the bridge probes are live-only"
    return crig.stage.planter  # the rig's ledgered canary planter


class Made:
    """Everything a probe creates, deleted in `finally` by the planter's own cleanup (its order, its identity read
    before every DELETE, its retention rule after a failed reader delete)."""

    def __init__(self, p: CanaryPlanter) -> None:
        self.p = p
        self.items: list[tuple[str, str]] = []
        self.passing: list[str] = []  # probes whose evidence is written: they pass once this cleanup does

    def create(self, cls: str, body: dict[str, Any]) -> str:
        time.sleep(PACE_S)
        rid = self.p.create(cls, body)
        self.items.append((cls, rid))
        created: list[list[str]] = CRESULTS["p4_created"]
        created.append([cls, rid])
        return rid

    def drop(self, cls: str, rid: str) -> None:
        time.sleep(PACE_S)
        self.p.remove(cls, rid)
        self.items.remove((cls, rid))

    def gone(self, cls: str, rid: str) -> None:
        """The bridge removed it itself (cascade, a probe's subject) and the caller SAW it absent: ledger-only, never
        a second DELETE; `planter.forget` re-reads it and refuses if it is back."""
        self.p.forget(cls, rid)
        self.items.remove((cls, rid))

    def close(self) -> None:
        """One cleanup, the planter's: `cleanup(select)` over this probe's items (the retention
        rule lives in canary.py only). A leftover fails the probe; the rig's recovery still has the ledger. Only a
        clean cleanup marks this probe's `passing` names successful."""
        mine = set(self.items)
        errors = self.p.cleanup(lambda x: x in mine)
        self.items = [x for x in self.items if x in set(self.p.created)]
        assert not errors, errors
        for name in self.passing:
            _results()[name] = True
        self.passing = []


def _sensor(made: Made, sym: str, *, recycle: bool = False) -> str:
    return made.create("sensors", {"name": f"hue_bridge_ui p4 {sym}", "type": "CLIPGenericStatus",
                                   "uniqueid": f"hue-bridge-ui-p4-{sym}", "state": {"status": 0},
                                   **BASE, "recycle": recycle})


# /members compile every form with `autodelete:false`. Measured on a live run (2026-11-02 18:37Z): the bridge
# refuses that key on some forms (error 6 "parameter, autodelete, not available"). Each form's answer is recorded here
# and the schedule is then created without the key.
AUTODELETE_REFUSED: dict[str, str] = {}


def _schedule(made: Made, sym: str, clock: str, localtime: str, *, user: str = CANARY_KEY_SLOT) -> str:
    body = {"name": f"hue_bridge_ui p4 {sym}", "description": f"hue_bridge_ui p4 {sym}",
            "command": {"address": f"{user}/sensors/{clock}/state", "method": "PUT", "body": {"status": 1}},
            "localtime": localtime, "status": "enabled", "autodelete": False, "recycle": False}
    try:
        return made.create("schedules", body)
    except CanaryError as e:
        if "parameter, autodelete, not available" not in str(e):
            raise
        AUTODELETE_REFUSED[sym] = _scrub(str(e))
        return made.create("schedules", {k: v for k, v in body.items() if k != "autodelete"})


def _link(made: Made, sym: str, links: list[str], classid: int = 10500) -> str:
    return made.create("resourcelinks", {"name": f"hue_bridge_ui p4 {sym}", "description": f"hue_bridge_ui p4 probe {sym}",
                                         "type": "Link", "classid": classid, "recycle": False, "links": links})


def _ok(name: str, fn: Callable[[], dict[str, Any]], made: Made | None) -> None:
    """Run one probe; its JSON is evidence whatever it found. A probe passes when it ran to completion and its
    own cleanup succeeded (the probes MEASURE, they do not gate a behaviour): it stays False here and `made.close()`
    marks it; with no `made` the caller marks it after its own last check."""
    _results()[name] = False
    data = fn()
    write_evidence(name, data)
    if made is not None:
        made.passing.append(name)


# --------------------------------------------------------------------------------------------- schedules

class Poller:
    """Background reads every 2 s: each clock sensor's distinct `lastupdated` values, and each schedule's
    `status`/`starttime`/`localtime` transitions, stamped with the bridge's UTC."""

    def __init__(self, b: Bridge, sensors: dict[str, str], schedules: dict[str, str]) -> None:
        self.b, self.sensors, self.schedules = b, sensors, schedules
        self.fires: dict[str, list[str]] = {k: [] for k in sensors}
        self.trace: dict[str, list[dict[str, Any]]] = {}  # per schedule, from the poll after its POST
        self.errors: list[str] = []
        self.stop = threading.Event()
        self.t = threading.Thread(target=self._run, daemon=True)

    def poll(self) -> None:
        # the watched set BEFORE the read: a schedule registered while `full()` is in flight is
        # not in that read, and must not get a `present: false` row stamped before it existed
        watched = dict(self.schedules)
        full = self.b.full()
        utc = full["config"]["UTC"]
        for k, sid in self.sensors.items():
            lu = full["sensors"].get(sid, {}).get("state", {}).get("lastupdated")
            if lu not in (None, "none") and (not self.fires[k] or self.fires[k][-1] != lu):
                self.fires[k].append(str(lu))
        for k, sch in watched.items():  # grows while the installs run
            body = full["schedules"].get(sch)
            row = {"status": None, "starttime": None, "localtime": None, "present": False} if body is None else \
                {"status": body.get("status"), "starttime": body.get("starttime"), "localtime": body.get("localtime"),
                 "time": body.get("time"), "present": True}
            trace = self.trace.setdefault(k, [])
            if not trace or {x: y for x, y in trace[-1].items() if x != "utc"} != row:
                trace.append({"utc": utc, **row})

    def _run(self) -> None:
        while not self.stop.wait(2.0):
            try:
                self.poll()
            except Exception as e:  # a missed read is a gap in the trace, recorded, never fatal
                self.errors.append(f"{type(e).__name__}: {e}")

    def __enter__(self) -> Poller:
        self.poll()
        self.t.start()
        return self

    def __exit__(self, *exc: object) -> None:
        self.stop.set()
        self.t.join(10)


def _offsets(fires: list[str], initial: str | None, due_utc: datetime) -> list[float]:
    return [(_parse(f) - due_utc).total_seconds() for f in fires if f != initial]


class Installed:
    """The schedule installs of `test_schedule_forms`. Each schedule's due time and clock baseline come from the
    bridge right BEFORE its own POST: installing all of them, W-form autodelete retries
    included, can take longer than LEAD_S, so one due time computed before the batch could pass before a schedule
    exists, and a baseline read after the batch could already hold a fire."""

    def __init__(self) -> None:
        self.due: dict[str, datetime] = {}
        self.forms: dict[str, str] = {}
        self.initial: dict[str, Any] = {}
        self.created: dict[str, dict[str, Any]] = {}
        self.installed_utc: dict[str, str] = {}
        self.schedules: dict[str, str] = {}

    def install(self, br: Bridge, made: Made, k: str, clock: str, user: str = CANARY_KEY_SLOT) -> None:
        self.initial[k] = br.get(f"sensors/{clock}")["state"].get("lastupdated")
        self.installed_utc[k] = br.get("config")["UTC"]
        # F5 trials are independent: each its own due second, F5_STAGGER_S apart (a live run: five F5
        # schedules sharing one due second all fired in the same second: no jitter could be told apart)
        stagger = F5_STAGGER_S * int(k[3:]) if k.startswith("f5_") else 0
        d = (br.local_now() + timedelta(seconds=LEAD_S + stagger)).replace(microsecond=0)
        hms = d.strftime("%H:%M:%S")
        self.forms[k] = {"f2": d.strftime(LT), "nokey": d.strftime(LT), "f1": f"W127/T{hms}",
                         "f4": "R03/PT00:01:00"}.get(k, f"W127/T{hms}A00:00:30")
        self.due[k] = d
        sid = _schedule(made, k, clock, self.forms[k], user=user)
        # its readback NOW, before the next install (after the batch it may already hold a fire),
        # through the planter's identity predicate (an autodeleted id reused is never read as ours)
        self.created[k] = made.p.read("schedules", sid)
        self.schedules[k] = sid


def test_schedule_forms(br: Bridge, planter: CanaryPlanter) -> None:
    """F1, F2, F4, F5 (x5) and the absent-key schedule, installed together and watched in one window."""
    made = Made(planter)
    absent = "".join(secrets.choice(string.ascii_letters + string.digits) for _ in range(40))
    try:
        keys = ["f2", "f1", "f4", "nokey"] + [f"f5_{i}" for i in range(5)]
        sensors = {k: _sensor(made, k) for k in keys}
        inst = Installed()
        # the poller watches from the first install on: F4 fires every 60 s from its POST, so a
        # slow batch (W-form retries) would otherwise collapse its first fires into one `lastupdated`
        with Poller(br, sensors, inst.schedules) as poll:
            for k in keys:
                if k != "nokey":
                    inst.install(br, made, k, sensors[k])
            nokey_refused: str | None = None
            try:  # the bridge may refuse a command naming a username it does not hold: that is the answer then
                inst.install(br, made, "nokey", sensors["nokey"], user=f"/api/{absent}")
            except CanaryRefused as e:
                nokey_refused = _scrub(str(e))
                keys.remove("nokey")
            due, forms, initial, installed_utc, schedules = (inst.due, inst.forms, inst.initial, inst.installed_utc,
                                                             inst.schedules)
            created = {k: inst.created[k] for k in keys}
            # F4: three fires at +60/+120/+180 s from its starttime; then 70 s more must show no 4th
            f4_start = _parse(created["f4"].get("starttime") or installed_utc["f4"])
            end = max(max(br.to_utc(d) for d in due.values()) + timedelta(seconds=45),
                      f4_start + timedelta(seconds=180 + 70))
            while _parse(br.get("config")["UTC"]) < end:
                time.sleep(5)
            poll.poll()
        final = {k: br.get(f"schedules/{schedules[k]}") for k in keys}
        fires = {k: [f for f in poll.fires[k] if f != initial[k]] for k in keys}
        common = {"bridge_utc_minus_local_s": br.utc_minus_local.total_seconds(), "installed_utc": installed_utc,
                  "autodelete_false_refused": dict(AUTODELETE_REFUSED), "poll_errors": poll.errors}

        def one(k: str) -> dict[str, Any]:
            own_due = br.to_utc(due[k])
            return {"localtime_sent": forms[k], "due_local": due[k].strftime(LT), "created": created[k],
                    "final": final[k], "trace": poll.trace[k],
                    "clock_lastupdated_initial": initial[k], "fires_utc": fires[k], "due_utc": own_due.strftime(LT),
                    "fire_offsets_s": _offsets(fires[k], None, own_due)}

        _ok("f2_oneshot", lambda: {**common, **one("f2"), "post_fire_status": final["f2"].get("status"),
                                   "post_fire_starttime": final["f2"].get("starttime")}, made)
        _ok("f1_w127", lambda: {**common, **one("f1"), "starttime_before": created["f1"].get("starttime"),
                                "starttime_after": final["f1"].get("starttime")}, made)
        f4_offsets = [(_parse(f) - f4_start).total_seconds() for f in fires["f4"]]
        _ok("f4_r03", lambda: {**common, **one("f4"), "fire_count": len(fires["f4"]),
                               "fire_offsets_from_starttime_s": f4_offsets,
                               "post_final_status": final["f4"].get("status"),
                               "post_final_starttime": final["f4"].get("starttime")}, made)
        f5 = {k: one(k) for k in keys if k.startswith("f5_")}
        offs = [o for v in f5.values() for o in v["fire_offsets_s"]]
        _ok("f5_jitter", lambda: {**common, "trials": f5, "offsets_s": offs,
                                  "readback_localtime": [v["final"].get("localtime") for v in f5.values()],
                                  "spread_s": (max(offs) - min(offs)) if offs else None,
                                  "control_f1_offset_s": _offsets(fires["f1"], None, br.to_utc(due["f1"]))}, made)
        _ok("removed_key_schedule", lambda: {"create_refused": nokey_refused, "username_in_whitelist": False} if
            nokey_refused is not None else {
            **common, **one("nokey"), "username_in_whitelist": False, "create_refused": None,
            "note": "username never whitelisted (a removed generation cannot be produced: the local whitelist "
                    "DELETE is probed separately); the bridge sees the same thing at execution",
            "post_due_status": final["nokey"].get("status"), "fired": bool(fires["nokey"])}, made)
        _ok("whitelist_delete", lambda: {"request": "DELETE /api/<canary>/config/whitelist/<absent-username>",
                                         "username_in_whitelist": False, **planter.probe_whitelist_delete(absent)}, made)
    finally:
        made.close()


# ---------------------------------------------------------------------------------------- resourcelinks

def test_resourcelink_cap(br: Bridge, planter: CanaryPlanter) -> None:
    made = Made(planter)
    try:
        sensors = [_sensor(made, f"cap{i}") for i in range(65)]
        addrs = [f"/sensors/{s}" for s in sensors]
        out: dict[str, Any] = {"available_before": br.get("capabilities")["resourcelinks"]}
        for n in (64, 65):
            try:
                lid = _link(made, f"cap{n}", addrs[:n])
            except CanaryError as e:
                out[f"at_{n}"] = {"created": False, "bridge_error": _scrub(str(e))}
                continue
            out[f"at_{n}"] = {"created": True, "readback_links": len(br.get(f"resourcelinks/{lid}")["links"])}
            made.drop("resourcelinks", lid)
        _ok("rlink_cap", lambda: out, made)
    finally:
        made.close()


def test_resourcelink_dangling_entry(br: Bridge, planter: CanaryPlanter) -> None:
    made = Made(planter)
    try:
        s, t = _sensor(made, "dg-s"), _sensor(made, "dg-t")
        rid = made.create("rules", _rule("dg", s, t))
        lid = _link(made, "dangling", [f"/rules/{rid}", f"/sensors/{t}"])
        before = br.get(f"resourcelinks/{lid}")["links"]
        made.drop("rules", rid)
        reads = []
        for _ in range(5):  # the bridge may drop the entry asynchronously
            reads.append({"utc": br.get("config")["UTC"], "links": br.get(f"resourcelinks/{lid}")["links"]})
            time.sleep(2)
        after = reads[-1]["links"]
        _ok("rlink_dangling", lambda: {"links_before": before, "deleted": f"/rules/{rid}", "reads_after": reads,
                                       "entry": "dropped" if f"/rules/{rid}" not in after else "dangling"}, made)
    finally:
        made.close()


def test_resourcelink_cross_key(br: Bridge, planter: CanaryPlanter, crig: Rig) -> None:  # noqa: F811
    made = Made(planter)
    w = crig.w
    mem = {"name": "hue_bridge_ui p4 xkey", "type": "CLIPGenericStatus", "modelid": "HueBridgeUIMemory", "swversion": "1.0",
           "uniqueid": f"hue-bridge-ui-p4-xkey-{time.time_ns() % 10**9}", "manufacturername": "hue_bridge_ui",
           "state": {"status": 0}}
    rec = w.execute(Plan(w.bridge_id, "auto:p4-crosskey", (Op(OpKind.create, Address(Class.sensors, "$ref:m"), mem),)),
                    principal="ace")
    ours = rec.ops[0].addr.id
    try:
        out: dict[str, Any] = {"hue_bridge_ui_sensor": f"/sensors/{ours}"}
        try:
            lid = _link(made, "xkey", [f"/sensors/{ours}"])
            out.update(created=True, readback=br.get(f"resourcelinks/{lid}"))
        except CanaryError as e:
            out.update(created=False, bridge_error=_scrub(str(e)))
        _ok("rlink_crosskey", lambda: out, None)
    finally:
        try:
            made.close()  # the canary link first: while it names our sensor, the revert refuses reverse_ref
        finally:
            w.revert(rec.receipt_id, principal="ace")
    _results()["rlink_crosskey"] = True  # both cleanups went


def test_resourcelink_forward_cascade(br: Bridge, planter: CanaryPlanter) -> None:
    made = Made(planter)
    try:
        def scene(sym: str) -> str:
            return made.create("scenes", {"name": f"hue_bridge_ui p4 {sym}", "type": "LightScene", "lights": [LIGHT],
                                          "recycle": True})
        solo, shared = scene("cas-solo"), scene("cas-shared")
        b1 = _link(made, "cas-b1", [f"/scenes/{solo}", f"/scenes/{shared}"])
        b2 = _link(made, "cas-b2", [f"/scenes/{shared}"])
        pre = {s: br.get(f"scenes/{s}").get("recycle") for s in (solo, shared)}
        made.drop("resourcelinks", b1)
        reads = []
        for _ in range(5):
            sc = br.get("scenes")
            reads.append({"utc": br.get("config")["UTC"], "solo_present": solo in sc, "shared_present": shared in sc})
            time.sleep(2)
        solo_gone = not reads[-1]["solo_present"]
        if solo_gone:
            made.gone("scenes", solo)
        made.drop("resourcelinks", b2)
        reads2 = []
        for _ in range(5):
            sc = br.get("scenes")
            reads2.append({"utc": br.get("config")["UTC"], "shared_present": shared in sc})
            time.sleep(2)
        if not reads2[-1]["shared_present"]:
            made.gone("scenes", shared)
        _ok("rlink_cascade", lambda: {
            "recycle_readback": pre, "after_delete_b1": reads, "after_delete_b2": reads2,
            "unshared_recycle_true_scene_gc": solo_gone, "shared_scene_kept_while_linked": reads[-1]["shared_present"],
            "shared_scene_gc_after_last_link": not reads2[-1]["shared_present"]}, made)
    finally:
        made.close()


# ------------------------------------------------------------------------------------------ resourcedeleted

def _rule(sym: str, trigger: str, target: str) -> dict[str, Any]:
    return {"name": f"hue_bridge_ui p4 {sym}", "status": "enabled", "recycle": False,
            "conditions": [{"address": f"/sensors/{trigger}/state/status", "operator": "eq", "value": "9"}],
            "actions": [{"address": f"/sensors/{target}/state", "method": "PUT", "body": {"status": 1}}]}


def test_resourcedeleted_delay(br: Bridge, planter: CanaryPlanter) -> None:
    made = Made(planter)
    try:
        s, t = _sensor(made, "rd-s"), _sensor(made, "rd-t")
        rid = made.create("rules", _rule("rd", s, t))
        before = br.get(f"rules/{rid}")["status"]
        t0 = time.monotonic()
        utc0 = br.get("config")["UTC"]
        made.drop("sensors", s)
        reads = []
        status = before
        while time.monotonic() - t0 < 90:
            status = br.get(f"rules/{rid}")["status"]
            reads.append({"t_s": round(time.monotonic() - t0, 2), "status": status})
            if status == "resourcedeleted":
                break
            time.sleep(0.5)
        _ok("resourcedeleted", lambda: {
            "status_before": before, "sensor_deleted_utc": utc0, "reads": reads, "status_after": status,
            "delay_s": reads[-1]["t_s"] if status == "resourcedeleted" else None,
            "rule_body_after": br.get(f"rules/{rid}")}, made)
    finally:
        made.close()


# ---------------------------------------------------------------------------------------------- byte-equal

def test_zz_byte_equal(br: Bridge) -> None:
    """Last in the file: everything the probes created is gone; per-class id sets before/after (advisory)."""
    assert set(_results()) == set(P4_PROBES) - {"byte_equal"} and all(_results().values()), _results()
    post = br.full()
    created: list[list[str]] = CRESULTS["p4_created"]
    left = [f"/{c}/{i}" for c, i in created if i in post[c] and "hue_bridge_ui p4" in str(post[c][i].get("name", ""))]
    pre: dict[str, list[str]] = CRESULTS["p4_pre_ids"]
    diff = {c: {"added": sorted(set(post[c]) - set(pre[c])), "removed": sorted(set(pre[c]) - set(post[c]))}
            for c in PROBE_CLASSES}
    _ok("byte_equal", lambda: {"created": len(created), "left_on_bridge": left, "advisory_id_diff": diff}, None)
    assert left == [], left
    _results()["byte_equal"] = True  # only once nothing is left


def _scrub(text: str) -> str:
    return re.sub(r"/api/[^/\s\"']+/", "/api/***/", KEY_SHAPE.sub("***", text))[:400]
