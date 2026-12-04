"""The household's one-shot `PT` timer schedules run on the engine.

Every schedule on the four bridges is a one-shot timer, `PThh:mm:ss` (88) or `PThh:mm:ssAhh:mm:ss` (6), armed and
disarmed by `PUT /schedules/<id> {"status"}` from a rule (106 actions) and commanding a CLIP status sensor. Schedules
reach the engine only through the importer (`POST /schedules` stays refused), so every case stages its schedule and
CLIP sensor in the importer's persistence contract (`stage.py`: v1 body verbatim, command username an opaque
`src:<hash>` alias, `_import.bridge`, CLIP sensor `_owner = "<alias>@<bridge>"`), then drives the engine on a
virtual clock with real ticks.

Labels: what a timer does on a bridge (count from the arming write, end `disabled`, the two-sided `A` window) is
MODEL-ONLY here: `_oracle_*` below is the independent expectation, built from Hue's documented timer semantics and
bridge measurements of OTHER forms (one-shot and jitter). No `PT` timer was measured on a bridge and nothing here
reached a bulb through a real bridge: physical parity is unverified. Restart, outage and import handling are
engine-defined.
"""

from __future__ import annotations

import json
import random
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.engine.core import V1Error, _Internal
from hue_bridge_ui.engine.timers import command_path, command_principal, timer_of
from tests.engine.conftest import Rig
from tests.engine.fake_z2m import DIMMER, LIGHT8
from tests.engine.test_household_semantics import _id, _other_room_untouched, _rig, _sid
from tests.engine.test_safety import _reopen

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "house-a"
BRIDGE_A, BRIDGE_B = "EC5EEDFFFE000001", "EC5EEDFFFE000002"
ALIAS = "src:0123456789ab"


@pytest.fixture
def house(tmp_path: Path) -> Iterator[Rig]:
    r = _rig(tmp_path / "e")
    yield r
    r.e.store.close()


# ------------------------------------------------------------------ the importer's contract (stage.py)
def _clip(r: Rig, bridge: str = BRIDGE_A) -> str:
    """A CLIP status sensor as the importer stages it: bridge-scoped `_owner`."""
    sid = r.e.store.next_id("sensors")
    with r.e.store.txn() as t:
        t.write("sensors", sid, {"name": f"anim {sid}", "type": "CLIPGenericStatus", "modelid": "m",
                                 "manufacturername": "m", "swversion": "1", "uniqueid": f"u{sid}",
                                 "state": {"status": 0, "lastupdated": "none"}, "config": {"on": True, "reachable": True},
                                 "_owner": f"{ALIAS}@{bridge}", "_import": {"bridge": bridge, "cls": "sensors", "id": sid}})
    return sid


def _schedule(r: Rig, sensor: str, value: int, *, time: str = "PT00:00:06", status: str = "disabled",
              bridge: str = BRIDGE_A, autodelete: bool = False) -> str:
    """A schedule record exactly as the importer writes it (status kept, command rewritten, alias username)."""
    sid = r.e.store.next_id("schedules")
    with r.e.store.txn() as t:
        t.write("schedules", sid, {
            "name": f"step {value}", "description": f"anim[{value}]",
            "command": {"address": f"/api/{ALIAS}/sensors/{sensor}/state", "body": {"status": value}, "method": "PUT"},
            "time": time, "created": "2025-02-18T06:23:30", "status": status, "autodelete": autodelete,
            "starttime": "2026-06-06T10:22:31", "recycle": False,
            "_import": {"bridge": bridge, "cls": "schedules", "id": str(value)}})
    return sid


def _owner(r: Rig, sched: str) -> str:
    """The key the command runs as: in the household, the owner of every rule that arms or disarms it (106/106)."""
    rec = r.e.res["schedules"][sched]
    cmd = command_path(rec)
    assert cmd is not None
    return command_principal(rec, cmd[3], r.e.keys.by_username)


def _put(r: Rig, sched: str, body: Any, who: str | None = None, method: str = "PUT") -> Any:
    """A write to the schedule through the write door as `who` (default: its own command principal)."""
    try:
        with r.e.lock:
            r.e.apply_v1_write(_Internal(who or _owner(r, sched)), method, f"/schedules/{sched}", body)
    except V1Error as e:
        out: Any = e.envelope()
    else:
        out = [{"success": {f"/schedules/{sched}/{k}": v for k, v in (body or {}).items()}}]
    r.settle()
    return out


def _arm(r: Rig, sched: str, status: str = "enabled") -> Any:
    return _put(r, sched, {"status": status})


def _fires(r: Rig, sched: str) -> list[dict[str, Any]]:
    return [x for x in r.e.fires.records if x["kind"] == "intent" and x.get("schedule_id") == sched]


def _missed(r: Rig) -> list[dict[str, Any]]:
    return [x for x in r.e.fires.records if x["kind"] == "schedule_missed"]


def _status(r: Rig, sensor: str) -> Any:
    return r.e.res["sensors"][sensor]["state"]["status"]


# ------------------------------------------------------------------ independent expectation (model-only)
def _oracle_fires(arms: list[tuple[float, str]], seconds: float) -> list[float]:
    """Hue timer semantics, written apart from the engine: each `enabled` (re)starts the countdown from that write,
    `disabled` cancels it; a countdown that completes fires once and leaves the schedule disabled."""
    out: list[float] = []
    due: float | None = None
    for t, st in sorted(arms) + [(float("inf"), "end")]:
        if due is not None and due <= t:
            out.append(due)
            due = None
        if st == "enabled":
            due = t + seconds
        elif st == "disabled":
            due = None
    return out


# ------------------------------------------------------------------ both household forms, from the frozen exports
def test_every_household_schedule_is_a_runnable_timer() -> None:
    """All 94 schedules of the four exports parse as a one-shot timer (88 plain, 6 with an `A` window) and command a
    CLIP status sensor of their own bridge: the form `timer_of`/`command_path` execute."""
    plain = rand = 0
    for ip in ("192.0.2.122", "192.0.2.193", "192.0.2.201", "192.0.2.93"):
        d = json.loads((FIXTURES / ip / "v1_full.json").read_text(encoding="utf-8"))
        for s in d["schedules"].values():
            t = timer_of(s)
            assert t is not None, s.get("time")
            plain += t[1] == 0
            rand += t[1] > 0
            cmd = command_path(s)
            assert cmd is not None and cmd[0] == "PUT" and set(cmd[2]) == {"status"}
            p = cmd[1].strip("/").split("/")
            assert p[0] == "sensors" and p[2] == "state" and d["sensors"][p[1]]["type"] == "CLIPGenericStatus"
    assert (plain, rand) == (88, 6)


# ------------------------------------------------------------------ arm, fire, disarm
def test_armed_timer_fires_its_mapped_clip_command_once(house: Rig) -> None:
    r = house
    m = _clip(r)
    s = _schedule(r, m, 2)
    assert _arm(r, s) == [{"success": {f"/schedules/{s}/status": "enabled"}}]
    t0 = r.clock.now
    r.settle(5.8)
    assert _fires(r, s) == [] and _status(r, m) == 0
    r.settle(0.4)
    f = _fires(r, s)
    assert len(f) == 1 and abs(f[0]["t_mono"] - (t0 + 6)) <= 0.1 + 1e-9
    assert f[0]["principal"] == f"{ALIAS}@{BRIDGE_A}" and _status(r, m) == 2
    res = [x for x in r.e.fires.records if x["kind"] == "result" and x["of"] == f[0]["seq"]][0]
    assert res["actions"] == [{"address": f"/sensors/{m}/state", "publish": "none"}]
    got = r.write("GET", f"/schedules/{s}")
    assert got["status"] == "disabled" and not any(k.startswith("_") for k in got)  # f2_oneshot end state
    r.settle(20)
    assert len(_fires(r, s)) == 1


def test_rearm_restarts_the_countdown_and_disable_cancels_it(house: Rig) -> None:
    r = house
    m = _clip(r)
    s = _schedule(r, m, 3)
    t0 = r.clock.now
    _arm(r, s)
    r.settle(3)
    _arm(r, s)  # a new generation from now: the first countdown never fires
    r.settle(10)
    f = _fires(r, s)
    assert [x["gen"] for x in f] == [2]
    assert [round(x["t_mono"] - t0, 1) for x in f] == [round(t - t0, 1) for t in
                                                       _oracle_fires([(t0, "enabled"), (t0 + 3, "enabled")], 6)]
    s2 = _schedule(r, m, 4)
    _arm(r, s2)
    r.settle(3)
    _arm(r, s2, "disabled")
    r.settle(10)
    assert _fires(r, s2) == [] and _status(r, m) == 3
    assert r.e.res["schedules"][s2]["status"] == "disabled" and "_timer" not in r.e.res["schedules"][s2]


@pytest.mark.parametrize("seed", range(12))
def test_randomized_timer_fires_once_inside_its_window(house: Rig, seed: int) -> None:
    """The household's `PT00:00:02A00:00:01` form. Window drawn two-sided (f5_jitter, measured on a W-form only)."""
    r = house
    r.e.rng = random.Random(seed)
    m = _clip(r)
    s = _schedule(r, m, 5, time="PT00:00:02A00:00:01")
    t0 = r.clock.now
    _arm(r, s)
    due = r.e.res["schedules"][s]["_timer"]["due"] - r.clock.wall()
    assert 1 - 1e-6 <= due <= 3 + 1e-6
    r.settle(6)
    f = _fires(r, s)
    assert len(f) == 1 and abs(f[0]["t_mono"] - (t0 + due)) <= 0.1 + 1e-6 and _status(r, m) == 5


def test_randomized_draw_is_two_sided(house: Rig) -> None:
    r = house
    m = _clip(r)
    s = _schedule(r, m, 6, time="PT00:00:02A00:00:01")
    seen = set()
    for _ in range(30):
        _arm(r, s)
        seen.add(round(r.e.res["schedules"][s]["_timer"]["due"] - r.clock.wall()))
    _arm(r, s, "disabled")
    assert seen == {1, 2, 3}


# ------------------------------------------------------------------ the household animation chain (106 actions)
def _chain(r: Rig) -> tuple[str, str, str, list[str]]:
    """iConnectHue's shape: status N + `dx lastupdated` -> enable the next step's timer + light the room; a press
    starts it, another press disarms both timers (the stop rule)."""
    m = _clip(r)
    s_to2, s_to1 = _schedule(r, m, 2), _schedule(r, m, 1)
    sw = _sid(r.e, DIMMER, "switch")
    rules = []

    def rule(name: str, conds: list[dict[str, Any]], acts: list[dict[str, Any]]) -> None:
        rid = _id(r.write("POST", "/rules", {"name": name, "conditions": conds, "actions": acts}))
        rec = r.e.res["rules"][rid]
        rec["_owner"] = f"{ALIAS}@{BRIDGE_A}"  # as the importer stages it: the schedules' command username owns the rule
        with r.e.store.txn() as t:
            t.write("rules", rid, rec)
        rules.append(rid)

    rule("start", [{"address": f"/sensors/{sw}/state/buttonevent", "operator": "eq", "value": "1002"},
                   {"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}],
         [{"address": f"/schedules/{s_to2}", "method": "PUT", "body": {"status": "enabled"}}])
    rule("stop", [{"address": f"/sensors/{sw}/state/buttonevent", "operator": "eq", "value": "4002"},
                  {"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}],
         [{"address": f"/schedules/{s_to2}", "method": "PUT", "body": {"status": "disabled"}},
          {"address": f"/schedules/{s_to1}", "method": "PUT", "body": {"status": "disabled"}}])
    for want, nxt, bri in (("2", s_to1, 200), ("1", s_to2, 60)):
        rule(f"step{want}", [{"address": f"/sensors/{m}/state/status", "operator": "eq", "value": want},
                             {"address": f"/sensors/{m}/state/lastupdated", "operator": "dx"}],
             [{"address": f"/schedules/{nxt}", "method": "PUT", "body": {"status": "enabled"}},
              {"address": "/groups/82/action", "method": "PUT", "body": {"on": True, "bri": bri}}])
    return m, s_to2, s_to1, rules


def test_household_animation_chain_runs_and_stops_like_the_oracle(house: Rig) -> None:
    r = house
    m, s_to2, s_to1, _ = _chain(r)
    r.zb.press(DIMMER, "on_press_release")
    r.settle()
    t0 = r.clock.now
    seen: list[tuple[float, Any, Any]] = []
    for _ in range(320):  # 32 s, one 0.1 s tick at a time, watching the status sensor and the bulb
        before = _status(r, m)
        r.settle(0.1)
        if _status(r, m) != before:
            seen.append((round(r.clock.now - t0, 1), _status(r, m), r.zb.state[LIGHT8].get("brightness")))
    # oracle: each step re-arms the other timer at the instant it fires, so step k fires at 6k
    arms = [(t0, "enabled")]
    fires: list[float] = []
    while True:
        nxt = _oracle_fires(arms, 6)
        new = [t for t in nxt if t not in fires and t - t0 <= 32]
        if not new:
            break
        fires.append(new[0])
        arms.append((new[0], "enabled"))
    assert [t for t, _, _ in seen] == [round(t - t0, 1) for t in fires] == [6.0, 12.0, 18.0, 24.0, 30.0]
    assert [v for _, v, _ in seen] == [2, 1, 2, 1, 2]
    assert [b for _, _, b in seen] == [200, 60, 200, 60, 200]
    r.zb.press(DIMMER, "off_press_release")  # the stop rule disarms both timers
    r.settle(20)
    assert _status(r, m) == 2 and len(_fires(r, s_to2)) + len(_fires(r, s_to1)) == 5
    assert all(r.e.res["schedules"][s]["status"] == "disabled" for s in (s_to2, s_to1))
    _other_room_untouched(r)


# ------------------------------------------------------------------ mapped destination and principal
def test_command_runs_as_the_importing_bridge_owner(house: Rig) -> None:
    """The command's alias is bridge-scoped like the CLIP sensor's `_owner`: the same alias from another bridge is
    not the owner (error 1); a destination the importer marked stale is not available (error 3)."""
    r = house
    m = _clip(r, BRIDGE_A)
    ok, other = _schedule(r, m, 7, bridge=BRIDGE_A), _schedule(r, m, 8, bridge=BRIDGE_B)
    stale = _schedule(r, m, 9)
    r.e.res["schedules"][stale]["command"]["address"] = f"/api/{ALIAS}/sensors/stale-{BRIDGE_A}-204/state"
    for s in (ok, other, stale):
        _arm(r, s)
    r.settle(7)
    outcome = {x["of"]: x["actions"][0]["publish"] for x in r.e.fires.records if x["kind"] == "result"}
    assert [outcome[_fires(r, s)[0]["seq"]] for s in (ok, other, stale)] == ["none", "refused:1", "refused:3"]
    assert _status(r, m) == 7
    assert all(r.e.res["schedules"][s]["status"] == "disabled" for s in (ok, other, stale))


def test_only_status_is_writable_and_only_a_timer_arms(house: Rig) -> None:
    r = house
    m = _clip(r)
    s = _schedule(r, m, 2)
    assert _put(r, s, {"name": "x"})[0]["error"]["type"] == 6
    assert _put(r, s, {"status": "on"})[0]["error"]["type"] == 7
    w = _schedule(r, m, 3, time="W127/T07:00:00")
    assert _put(r, w, {"status": "enabled"})[0]["error"]["type"] == 6
    assert r.write("POST", "/schedules", {"name": "t", "time": "PT00:00:06"})[0]["error"]["type"] == 4


def test_a_schedule_cannot_be_deleted_or_written_below_its_id(house: Rig) -> None:
    """Only the status PUT is open: an imported schedule has no `_owner`, and a delete could never be undone
    (`POST /schedules` is refused), leaving its arming rules pointing at nothing."""
    r = house
    s = _schedule(r, _clip(r), 2)
    for who in (r.canary, r.web):
        assert r.write("DELETE", f"/schedules/{s}", who=who)[0]["error"]["type"] == 4
    assert _put(r, s, None, method="DELETE")[0]["error"]["type"] == 4
    assert _put(r, s, {"status": "enabled"}, who=None)[0] == {"success": {f"/schedules/{s}/status": "enabled"}}
    assert r.write("PUT", f"/schedules/{s}/command", {"body": {}}, who=r.web)[0]["error"]["type"] == 3
    assert s in r.e.res["schedules"]


def test_only_the_command_owner_may_arm_or_disarm(house: Rig) -> None:
    """Another key, refused a direct write to the CLIP sensor (error 1), cannot reach it by arming the timer."""
    r = house
    m = _clip(r)
    s = _schedule(r, m, 2)
    for who in (r.canary, r.web):
        assert r.write("PUT", f"/sensors/{m}/state", {"status": 2}, who=who)[0]["error"]["type"] == 1
        assert r.write("PUT", f"/schedules/{s}", {"status": "enabled"}, who=who)[0]["error"]["type"] == 1
    assert _put(r, s, {"status": "enabled"}, who=f"{ALIAS}@{BRIDGE_B}")[0]["error"]["type"] == 1  # same alias, other bridge
    r.settle(10)
    assert _fires(r, s) == [] and _status(r, m) == 0 and "_timer" not in r.e.res["schedules"][s]
    _arm(r, s)
    assert r.write("PUT", f"/schedules/{s}", {"status": "disabled"}, who=r.canary)[0]["error"]["type"] == 1
    r.settle(7)
    assert len(_fires(r, s)) == 1 and _status(r, m) == 2


def test_schedule_without_a_command_owner_is_refused_to_everyone(house: Rig) -> None:
    """A schedule whose command is not `/api/<user>/...` (or absent) has no principal to check: fail closed, so an
    unrelated key cannot disarm an enabled one."""
    r = house
    m = _clip(r)
    s = _schedule(r, m, 2)
    with r.e.store.txn() as t:
        rec = dict(r.e.res["schedules"][s], command={}, status="enabled")
        t.write("schedules", s, rec)
    for who in (r.canary, r.web):
        for st in ("disabled", "enabled"):
            assert r.write("PUT", f"/schedules/{s}", {"status": st}, who=who)[0]["error"]["type"] == 1
    assert r.e.res["schedules"][s]["status"] == "enabled"


# ------------------------------------------------------------------ overdue (engine-defined)
def test_imported_enabled_timer_is_disarmed_never_fired(house: Rig) -> None:
    """The importer keeps `status` verbatim; an `enabled` timer's countdown ran on the source bridge, so the engine
    has no due time it can trust: it is disarmed and logged, never fired (no blind stale write)."""
    r = house
    m = _clip(r)
    s = _schedule(r, m, 2, status="enabled")
    r.settle(10)
    assert _fires(r, s) == [] and _status(r, m) == 0
    assert r.e.res["schedules"][s]["status"] == "disabled"
    assert [(x["schedule_id"], x["reason"]) for x in _missed(r)] == [(s, "not_armed_here")]


@pytest.mark.parametrize("down_s,fires", [(15, True), (60, False)], ids=["inside-grace", "past-grace"])
def test_timer_due_while_the_gate_is_shut(house: Rig, down_s: int, fires: bool) -> None:
    """Due 8 s into an outage: fired on reconnect if that is within the 30 s grace (the ddx rule), else
    disarmed as `schedule_missed`/late, never fired late."""
    r = house
    m = _clip(r)
    s = _schedule(r, m, 2, time="PT00:00:10")
    _arm(r, s)
    r.settle(2)
    r.zb.drop_connection()
    r.settle(down_s)
    assert _fires(r, s) == []
    r.zb.reconnect()
    r.settle(12)
    assert (len(_fires(r, s)) == 1) is fires and (_status(r, m) == 2) is fires
    assert r.e.res["schedules"][s]["status"] == "disabled"
    assert [x["reason"] for x in _missed(r)] == ([] if fires else ["late"])


def test_overdue_animation_step_after_manual_change_is_not_run(house: Rig) -> None:
    """engine-defined (the ddx `manual_override` rule, for a timer): a step comes due while the link is down and a
    light was changed by hand meanwhile; running it on reconnect would drive the room over that change."""
    r = house
    m, s_to2, s_to1, _ = _chain(r)
    r.zb.press(DIMMER, "on_press_release")
    r.settle(1)
    r.zb.drop_connection()
    r.settle(1)
    r.zb.wall_switch(LIGHT8, state="ON", brightness=60)  # unseen: the link is down
    r.settle(8)  # the 6 s step came due during the outage
    r.zb.reconnect()
    r.settle(15)
    assert _fires(r, s_to2) == [] and _fires(r, s_to1) == [] and _status(r, m) == 0
    assert r.zb.state[LIGHT8]["brightness"] == 60
    assert [(x["schedule_id"], x["reason"]) for x in _missed(r)] == [(s_to2, "manual_override")]
    assert r.e.res["schedules"][s_to2]["status"] == "disabled"
    _other_room_untouched(r)


# ------------------------------------------------------------------ restart: persisted, at most once
def _restart(r: Rig, after_s: float) -> Rig:
    wall = r.clock.wall()
    zb = r.zb
    r.e.store.close()
    zb.drop_connection()
    assert r.state_dir is not None
    r2 = _reopen(r.state_dir, zb, 30.0, wall + after_s)
    r2.e.connect()
    return r2


def test_fired_timer_never_fires_again_after_restart(tmp_path: Path) -> None:
    r = _rig(tmp_path / "e")
    m = _clip(r)
    s = _schedule(r, m, 2)
    _arm(r, s)
    r.settle(7)
    assert len(_fires(r, s)) == 1
    stamp = r.e.res["sensors"][m]["state"]["lastupdated"]
    r2 = _restart(r, 1)
    try:
        r2.settle(30)
        assert r2.e.res["sensors"][m]["state"]["lastupdated"] == stamp  # the fire log reloads the first intent:
        assert len([x for x in r2.e.fires.records if x.get("schedule_id") == s and x["kind"] == "intent"]) == 1
    finally:
        r2.e.store.close()


@pytest.mark.parametrize("down_s,fires", [(10, True), (100, False)], ids=["restart-before-due", "restart-long-after"])
def test_armed_timer_survives_restart(tmp_path: Path, down_s: float, fires: bool) -> None:
    """Armed 60 s timer; the process dies 3 s in. The persisted due is re-read: on time if the engine is back in time,
    `schedule_missed`/late if it came back long after (63 + grace < 103)."""
    r = _rig(tmp_path / "e")
    m = _clip(r)
    s = _schedule(r, m, 2, time="PT00:01:00")
    _arm(r, s)
    due_wall = r.e.res["schedules"][s]["_timer"]["due"]
    r.settle(3)
    r2 = _restart(r, down_s)
    try:
        r2.settle(70)
        f = [x for x in r2.e.fires.records if x["kind"] == "intent" and x.get("schedule_id") == s]
        assert (len(f) == 1) is fires and (_status(r2, m) == 2) is fires
        if fires:
            assert abs(f[0]["t_wall"] - due_wall) <= 0.1 + 1e-6
        else:
            assert [x["reason"] for x in _missed(r2)] == ["late"]
        assert r2.e.res["schedules"][s]["status"] == "disabled" and "_timer" not in r2.e.res["schedules"][s]
    finally:
        r2.e.store.close()


def test_crash_between_disarm_and_command_does_not_refire(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """At most once: the disarm is journaled before the command runs. A process killed between the two loses the
    command (its intent is marked `interrupted`) and the restarted engine does not fire that generation again."""
    r = _rig(tmp_path / "e")
    m = _clip(r)
    s = _schedule(r, m, 2)
    _arm(r, s)

    def die(*_: Any) -> Any:
        raise SystemExit("killed mid-fire")

    monkeypatch.setattr(r.e, "_apply_as", die)
    with pytest.raises(SystemExit):
        r.settle(7)
    r2 = _restart(r, 1)
    try:
        r2.settle(20)
        assert _status(r2, m) == 0 and r2.e.res["schedules"][s]["status"] == "disabled"
        intents = [x for x in r2.e.fires.records if x["kind"] == "intent" and x.get("schedule_id") == s]
        assert len(intents) == 1
        assert any(x["kind"] == "interrupted" and x["of"] == intents[0]["seq"] for x in r2.e.fires.records)
    finally:
        r2.e.store.close()
