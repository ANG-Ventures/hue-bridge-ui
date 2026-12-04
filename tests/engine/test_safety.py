"""Engineered safety drills, each with a negative control, under both retain profiles.

The drills drive the PHYSICAL path: a fake-Z2M RWL022 dimmer (`on_press_release` -> buttonevent 1002)
and an SML003 (occupancy / illuminance), so the accessory event model, the transport gate and the restart rule
are exercised from MQTT inward. Each drill reads the effect off the fake bulb (Z2M side) and off the
engine's `fires/` records, never off the engine's own claim alone.
"""

from __future__ import annotations

import math
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.engine.core import Engine, kill_switch, StartRefused
from tests.engine.conftest import Rig, make_rig
from tests.engine.fake_z2m import BENCH_PROFILE, DIMMER, LIGHT8, MOTION, Z2M_DEFAULT_PROFILE, FakeBroker
from tests._fixtures import HOUSE_TZ

BASELINE_S = 12.0
PROFILES = [BENCH_PROFILE, Z2M_DEFAULT_PROFILE]
GRACES = [0.0, 30.0, math.inf]


def _sid(e: Engine, ieee: str, kind: str) -> str:
    return str(e.store.meta["sensormap"][f"{ieee}/{kind}"])


def _press_rule(r: Rig, *, bri: int = 150, button: int = 1002) -> str:
    sid = _sid(r.e, DIMMER, "switch")
    out = r.write("POST", "/rules", {"name": f"press {bri}", "conditions": [
        {"address": f"/sensors/{sid}/state/buttonevent", "operator": "eq", "value": str(button)},
        {"address": f"/sensors/{sid}/state/lastupdated", "operator": "dx"}],
        "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True, "bri": bri}}]})
    return str(out[0]["success"]["id"])


def _toggle_count_rule(r: Rig) -> tuple[str, str]:
    """A press counter: each press bumps a memory sensor 0->1->0 (two rules), so the fire count is exact."""
    out = r.write("POST", "/sensors", {"name": "count", "type": "CLIPGenericStatus", "modelid": "m",
                                       "manufacturername": "m", "swversion": "1", "uniqueid": "cnt",
                                       "state": {"status": 0}})
    mem = str(out[0]["success"]["id"])
    rid = _press_rule(r)
    return mem, rid


def _intents(r: Rig, rid: str) -> int:
    return sum(1 for x in r.e.fires.records if x["kind"] == "intent" and x.get("rule_id") == rid)


def _bulb(r: Rig) -> dict[str, Any]:
    return dict(r.zb.state[LIGHT8])


@pytest.fixture(params=PROFILES)
def prof(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Rig]:
    r = make_rig(tmp_path / "engine", profile=request.param)
    yield r
    r.e.store.close()


# ------------------------------------------------------------------ reconnect
def test_reconnect_presses_fire_while_up_only(prof: Rig) -> None:
    r = prof
    rid = _press_rule(r)
    for _ in range(3):
        r.zb.press(DIMMER, "on_press_release")
        r.settle(1.2)
    r.zb.drop_connection()
    r.settle()
    for _ in range(2):
        r.zb.press(DIMMER, "on_press_release")  # lost: the broker queues nothing for a clean session
        r.settle(1.2)
    r.zb.reconnect()
    r.settle(10.5)  # the baseline window
    assert r.e.gate() is None
    r.zb.press(DIMMER, "on_press_release")  # the first press after reconnect fires (an edge)
    r.settle(1.2)
    assert _intents(r, rid) == 4


def test_reconnect_control_no_drop(prof: Rig) -> None:
    r = prof
    rid = _press_rule(r)
    for _ in range(6):
        r.zb.press(DIMMER, "on_press_release")
        r.settle(1.2)
    assert _intents(r, rid) == 6


def test_clean_session_never_gets_the_queue(prof: Rig) -> None:
    r = prof
    rid = _press_rule(r)
    r.zb.drop_connection()
    r.zb.press(DIMMER, "on_press_release")
    assert r.zb.persistent_session_queue(), "the fake queued the press (a persistent session would deliver it)"
    r.zb.reconnect()
    r.settle(10.5)
    assert _intents(r, rid) == 0
    assert not r.zb.persistent_session_queue()


def test_dup_redelivery_fires_once(prof: Rig) -> None:
    r = prof
    rid = _press_rule(r)
    r.zb.redeliver(DIMMER, "on_press_release", dup=False)
    r.zb.redeliver(DIMMER, "on_press_release", dup=True)  # the same frame again within 2 s, DUP set
    r.settle(1.2)
    assert _intents(r, rid) == 1
    assert r.e.counters["mqtt_dup_dropped"] == 1
    # control: a second real press (no DUP) is an event
    r.zb.redeliver(DIMMER, "on_press_release", dup=False)
    r.settle(1.2)
    assert _intents(r, rid) == 2


def test_retained_action_is_dropped_and_counted(prof: Rig) -> None:
    r = prof
    rid = _press_rule(r)
    r.zb.press(DIMMER, "on_press_release", retain=True)
    r.settle(1.2)
    assert _intents(r, rid) == 0 and r.e.counters["retained_action"] == 1
    assert any(k == "retained_action" for k, _ in r.e.alerts)
    r.zb.press(DIMMER, "on_press_release")  # control: the live one fires
    r.settle(1.2)
    assert _intents(r, rid) == 1


# ------------------------------------------------------------------ Z2M restart mid-window
def test_z2m_restart_inside_window_fires_nothing_then_next_press_once(prof: Rig) -> None:
    r = prof
    sid = _sid(r.e, DIMMER, "switch")
    out = r.write("POST", "/rules", {"name": "win", "conditions": [
        {"address": f"/sensors/{sid}/state/buttonevent", "operator": "eq", "value": "1002"},
        {"address": f"/sensors/{sid}/state/lastupdated", "operator": "dx"},
        {"address": "/config/localtime", "operator": "in", "value": "T11:00:00/T13:00:00"}],
        "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True, "bri": 99}}]})
    rid = str(out[0]["success"]["id"])
    n0 = len(r.e.fires.records)
    r.zb.z2m_restart()
    r.settle(11)
    assert not [x for x in r.e.fires.records[n0:] if x["kind"] == "intent"]
    r.zb.press(DIMMER, "on_press_release")
    r.settle(1.2)
    assert _intents(r, rid) == 1 and _bulb(r)["brightness"] == 99


# ------------------------------------------------------------------ countdown across outage + restart
def _countdown(r: Rig) -> tuple[str, str]:
    """press -> mem=1; mem ddx 10 s -> light off (+ mem 0)."""
    out = r.write("POST", "/sensors", {"name": "w", "type": "CLIPGenericStatus", "modelid": "m",
                                       "manufacturername": "m", "swversion": "1", "uniqueid": "w",
                                       "state": {"status": 0}})
    mem = str(out[0]["success"]["id"])
    sid = _sid(r.e, DIMMER, "switch")
    r.write("POST", "/rules", {"name": "arm", "conditions": [
        {"address": f"/sensors/{sid}/state/buttonevent", "operator": "eq", "value": "1002"},
        {"address": f"/sensors/{sid}/state/lastupdated", "operator": "dx"}],
        "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True, "bri": 200}},
                    {"address": f"/sensors/{mem}/state", "method": "PUT", "body": {"status": 1}}]})
    out = r.write("POST", "/rules", {"name": "off", "conditions": [
        {"address": f"/sensors/{mem}/state/status", "operator": "eq", "value": "1"},
        {"address": f"/sensors/{mem}/state/lastupdated", "operator": "ddx", "value": "PT00:00:10"}],
        "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": False}},
                    {"address": f"/sensors/{mem}/state", "method": "PUT", "body": {"status": 0}}]})
    return mem, str(out[0]["success"]["id"])


def _expect_late(grace: float, late_s: float) -> bool:
    """Does a countdown that came due `late_s` ago fire? (the restart rule)"""
    return late_s <= grace


@pytest.mark.parametrize("grace", GRACES, ids=["grace0", "grace30", "graceInf"])
@pytest.mark.parametrize("back_after", [20.0, 40.0], ids=["due+20", "due+40"])
@pytest.mark.parametrize("profile", PROFILES)
def test_countdown_across_outage(tmp_path: Path, grace: float, back_after: float, profile: str) -> None:
    r = make_rig(tmp_path / "e", profile=profile, late_grace_s=grace)
    try:
        _, off = _countdown(r)
        r.zb.press(DIMMER, "on_press_release")
        r.settle(1.0)
        assert _bulb(r)["state"] == "ON"
        r.zb.drop_connection()
        r.settle(10 + back_after - 1.0)  # outage covers the due time; transport back at due + back_after
        r.zb.reconnect()
        r.settle(11)  # baseline window
        # the countdown came due `back_after - 0` s before transport returned, + up to the window
        late = back_after + 10.0  # due time -> the window closing (10 s after reconnect, no baseline needed)
        fired = _intents(r, off) == 1
        if r.e.res["lights"] and profile == BENCH_PROFILE:
            late = back_after  # bench: retained light baselines arrive at once, the window closes at reconnect
        assert fired == _expect_late(grace, late), (grace, back_after, profile, late, fired)
        dropped = [x for x in r.e.fires.records if x["kind"] == "timer_dropped"]
        assert bool(dropped) == (not fired)
        assert (_bulb(r)["state"] == "OFF") == fired
    finally:
        r.e.store.close()


@pytest.mark.parametrize("grace", GRACES, ids=["grace0", "grace30", "graceInf"])
@pytest.mark.parametrize("down_s", [2.0, 25.0, 45.0], ids=["back-before-due", "due+20", "due+40"])
def test_countdown_across_engine_restart(tmp_path: Path, grace: float, down_s: float) -> None:
    """The engine process dies 5 s into a 10 s countdown and restarts `down_s` later (same wall clock)."""
    sd = tmp_path / "e"
    r = make_rig(sd, late_grace_s=grace)
    _, off = _countdown(r)
    r.zb.press(DIMMER, "on_press_release")
    r.settle(5.0)
    wall = r.clock.wall()
    zb = r.zb
    r.e.store.close()
    zb.drop_connection()
    # restart: a new process (a new monotonic origin), the wall clock moved on by down_s
    r2 = _reopen(sd, zb, grace, wall + down_s)
    try:
        r2.e.connect()
        late_at_gate = down_s - 5.0  # due 5 s after the crash; bench profile: retained baselines close the window
        if late_at_gate < 0:
            r2.settle(1.0)
            assert _intents(r2, off) == 0  # not yet due at the restart
            r2.settle(3.0)
            assert _intents(r2, off) == 1, "a countdown still in the future is re-armed and fires on time"
            return
        r2.settle(12)
        fired = _intents(r2, off) == 1
        assert fired == _expect_late(grace, late_at_gate), (grace, down_s, fired)
        assert bool([x for x in r2.e.fires.records if x["kind"] == "timer_dropped"]) == (not fired)
    finally:
        r2.e.store.close()


def _reopen(sd: Path, zb: FakeBroker, grace: float, wall_now: float) -> Rig:
    from hue_bridge_ui.engine.clock import VirtualClock
    from hue_bridge_ui.engine.core import EngineConfig
    from tests.engine.conftest import ENGINE_ID, Rig, _key
    from hue_bridge_ui.engine.core import Principal

    clock = VirtualClock(tz=HOUSE_TZ, wall0=wall_now)
    zb.now = clock.monotonic
    e = Engine(EngineConfig(ENGINE_ID, enabled=True, late_grace_s=grace, light_ids={LIGHT8: "8"},
                            group_ids={"82": "82"}), state_dir=sd, clock=clock, transport=zb)
    wk, wu = _key(e, "hue_bridge_ui#web")
    ck, cu = _key(e, "hue_bridge_ui#canary")
    return Rig(e, zb, clock, Principal(wk, "hue_bridge_ui#web"), wu, Principal(ck, "hue_bridge_ui#canary"), cu, sd)


# ------------------------------------------------------------------ motion across outage (level attributes)
@pytest.mark.parametrize("before,after,events", [(True, True, 0), (False, True, 1)])
def test_motion_across_outage(prof: Rig, before: bool, after: bool, events: int) -> None:
    r = prof
    pid = _sid(r.e, MOTION, "presence")
    out = r.write("POST", "/rules", {"name": "pir", "conditions": [
        {"address": f"/sensors/{pid}/state/presence", "operator": "dx"}],
        "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True, "bri": 120}}]})
    rid = str(out[0]["success"]["id"])
    r.zb.motion(MOTION, occupancy=before)
    r.settle(1)
    n = _intents(r, rid)
    r.zb.drop_connection()
    r.settle(2)
    r.zb.reconnect()
    r.zb.motion(MOTION, occupancy=after)  # the first message after reconnect
    r.settle(11)
    assert _intents(r, rid) - n == events


# ------------------------------------------------------------------ light baseline (stale)
def test_light_without_baseline_stays_stale_and_actions_drop(tmp_path: Path) -> None:
    zb = FakeBroker(profile=Z2M_DEFAULT_PROFILE)
    zb.no_get.add(LIGHT8)
    r = make_rig(tmp_path / "e", zb=zb)
    try:
        r.settle(11)
        assert "8" in r.e.health()["stale_devices"]
        rid = _press_rule(r)
        r.zb.press(DIMMER, "on_press_release")
        r.settle(1.2)
        assert _intents(r, rid) == 1
        assert r.e.counters["actuation_dropped"] >= 1
        assert not [f for f in r.zb.frames if f[0] == "in" and f[1].endswith(f"{LIGHT8}/set")]
    finally:
        r.e.store.close()


def test_light_baseline_by_get_control(tmp_path: Path) -> None:
    r = make_rig(tmp_path / "e", profile=Z2M_DEFAULT_PROFILE)  # not retained: the /get after 5 s baselines it
    try:
        r.settle(11)
        assert "8" not in r.e.health()["stale_devices"]
        assert any(f[1].endswith(f"{LIGHT8}/get") for f in r.zb.frames if f[0] == "in")
    finally:
        r.e.store.close()


# ------------------------------------------------------------------ kill switch
def test_kill_switch_values() -> None:
    assert kill_switch({}) is False
    assert kill_switch({"HUE_BRIDGE_UI_ENGINE": "off"}) is False
    assert kill_switch({"HUE_BRIDGE_UI_ENGINE": "on"}) is True
    with pytest.raises(StartRefused):
        kill_switch({"HUE_BRIDGE_UI_ENGINE": "yes"})


def test_kill_switch_off(tmp_path: Path) -> None:
    sd = tmp_path / "e"
    r = make_rig(sd)
    rid = _press_rule(r)
    r.e.store.close()
    zb = r.zb
    zb.drop_connection()
    off = make_rig(sd, enabled=False, zb=zb, connect=False)
    try:
        off.e.connect()
        off.settle(11)
        sent0 = len(off.e.publisher.sent)
        for _ in range(10):
            off.zb.press(DIMMER, "on_press_release")
            off.settle(1.2)
        assert len(off.e.publisher.sent) == sent0 == 0
        assert _intents(off, rid) == 0
        assert sum(1 for x in off.e.sse if x["type"] == "button") == 10  # positive control: tiles still live
        out = off.write("PUT", "/groups/82/action", {"on": True})
        assert out[0]["error"]["type"] == 901 and "disabled" in out[0]["error"]["description"]
        out = off.write("POST", "/rules", {"name": "x", "conditions": [], "actions": []})
        assert out[0]["error"]["type"] == 901
        assert off.write("GET", "/lights")["8"]["state"] is not None  # reads served
    finally:
        off.e.store.close()


def test_kill_switch_countdown_due_during_off_follows_grace(tmp_path: Path) -> None:
    for grace, fires in ((30.0, True), (0.0, False)):
        sd = tmp_path / f"g{grace}"
        r = make_rig(sd, late_grace_s=grace)
        _, off = _countdown(r)
        r.zb.press(DIMMER, "on_press_release")
        r.settle(1)
        wall = r.clock.wall()
        zb = r.zb
        r.e.store.close()
        zb.drop_connection()
        o = _reopen(sd, zb, grace, wall)
        o.e.enabled = False
        o.e.connect()
        o.settle(14)  # due during off: nothing
        assert _intents(o, off) == 0
        wall = o.clock.wall()
        o.e.store.close()
        zb.drop_connection()
        on = _reopen(sd, zb, grace, wall)  # back `on` (restart), 5 s past due
        on.e.connect()
        on.settle(2)
        assert (_intents(on, off) == 1) == fires, grace
        on.e.store.close()


# ------------------------------------------------------------------ the write door under off / transport down
def test_write_door_refuses_under_transport_down(rig: Rig) -> None:
    r = rig
    out = r.write("POST", "/sensors", {"name": "m", "type": "CLIPGenericStatus", "modelid": "m",
                                       "manufacturername": "m", "swversion": "1", "uniqueid": "m1",
                                       "state": {"status": 0}})
    mem = out[0]["success"]["id"]
    r.zb.drop_connection()
    r.settle()
    out = r.write("PUT", f"/sensors/{mem}/state", {"status": 1})
    assert out[0]["error"] == {"type": 901, "address": f"/sensors/{mem}/state", "description": "transport down"}
    assert r.e.res["sensors"][mem]["state"]["status"] == 0
    out = r.write("PUT", "/groups/82/action", {"on": True})
    assert out[0]["error"]["type"] == 901
    # control: structural CRUD still works (it actuates nothing)
    out = r.write("PUT", f"/sensors/{mem}", {"name": "renamed"})
    assert "success" in out[0]


# ------------------------------------------------------------------ mirror / echo
def _fire_once(r: Rig) -> str:
    rid = _press_rule(r, bri=180)
    pid = _sid(r.e, MOTION, "presence")
    r.write("POST", "/rules", {"name": "watch", "conditions": [
        {"address": "/lights/8/state/bri", "operator": "dx"}],
        "actions": [{"address": f"/sensors/{pid}/state", "method": "PUT", "body": {"presence": True}}]})
    r.zb.press(DIMMER, "on_press_release")
    return rid


def _light_events(r: Rig) -> int:
    return sum(1 for x in r.e.fires.records if x["kind"] == "intent" and x.get("rule_name") == "watch")


@pytest.mark.parametrize("late", [0.5, 4.0], ids=["echo@0.5s", "echo@deadline+1s"])
def test_equal_echo_is_no_event(rig: Rig, late: float) -> None:
    r = rig
    r.zb.late = late
    _fire_once(r)
    r.settle(late + 1)
    # the engine's own write changed bri (an event inside the chain: 1 watch fire) and the echo adds none
    assert _light_events(r) == 1
    assert r.e.counters["mirror_divergence"] == 0


@pytest.mark.parametrize("late", [0.5, 4.0], ids=["before-deadline", "after-deadline"])
def test_differing_echo_is_an_event(rig: Rig, late: float) -> None:
    r = rig
    _fire_once(r)
    r.settle(0.2)
    n = _light_events(r)
    r.settle(late)
    r.zb.wall_switch(LIGHT8, brightness=33)  # a bulb / user disagreeing with the mirror
    r.settle(0.5)
    assert _light_events(r) == n + 1
    assert r.e.res["lights"]["8"]["state"]["bri"] == 33


def test_no_echo_get_reconciles(rig: Rig) -> None:
    r = rig
    r.zb.refuse.add(LIGHT8)  # the bulb did not take the write: no echo
    _fire_once(r)
    r.settle(4.0)  # past the deadline -> /get -> the reply differs from the mirror -> reconcile
    assert any(f[1].endswith(f"{LIGHT8}/get") for f in r.zb.frames if f[0] == "in")
    assert r.e.counters["mirror_divergence"] == 1
    assert r.e.res["lights"]["8"]["state"]["bri"] == r.zb.state[LIGHT8]["brightness"]


# ------------------------------------------------------------------ groups
def test_group_membership_drift_updates_without_evaluation(rig: Rig) -> None:
    r = rig
    out = r.write("POST", "/rules", {"name": "g", "conditions": [
        {"address": "/groups/82/state/any_on", "operator": "dx"}],
        "actions": [{"address": "/lights/9/state", "method": "PUT", "body": {"on": True}}]})
    rid = out[0]["success"]["id"]
    r.zb.state["0x0017880108aaaa01"]["state"] = "ON"
    r.zb.retained_replay()
    r.settle(0.5)
    r.zb.group_membership(82, [LIGHT8, "0x0017880108aaaa01"])
    r.settle(0.5)
    assert r.e.res["groups"]["82"]["lights"] == ["8", "9"]
    assert r.e.res["groups"]["82"]["state"]["any_on"] is True
    assert _intents(r, rid) == 0  # a structural change is not a state event
    r.zb.delete_group(82)
    r.settle(0.5)
    assert "82" not in r.e.res["groups"]
    assert r.write("GET", "/groups/82")[0]["error"]["type"] == 3


# ------------------------------------------------------------------ overload
def test_overload_fails_closed_then_recovers(rig: Rig) -> None:
    r = rig
    rid = _press_rule(r)
    for _ in range(1001):
        r.zb.press(DIMMER, "on_press_release")  # queued, not pumped
    assert r.e.overloaded
    assert any(k == "engine_overloaded" for k, _ in r.e.alerts)
    assert r.e.gate() is not None
    out = r.write("PUT", "/groups/82/action", {"on": True})
    assert out[0]["error"]["type"] == 901
    assert _intents(r, rid) == 0
    r.settle(11)  # drained -> re-baseline -> gate reopens
    assert not r.e.overloaded and r.e.gate() is None
    r.zb.press(DIMMER, "on_press_release")
    r.settle(1.2)
    assert _intents(r, rid) == 1


# ------------------------------------------------------------------ fire records
@pytest.mark.parametrize("crash_at", ["before-first-publish", "between-publishes", "after-last"])
def test_fire_records_across_a_crash(tmp_path: Path, crash_at: str) -> None:
    sd = tmp_path / "e"
    r = make_rig(sd)
    sid = _sid(r.e, DIMMER, "switch")
    out = r.write("POST", "/rules", {"name": "two", "conditions": [
        {"address": f"/sensors/{sid}/state/buttonevent", "operator": "eq", "value": "1002"},
        {"address": f"/sensors/{sid}/state/lastupdated", "operator": "dx"}],
        "actions": [{"address": "/lights/8/state", "method": "PUT", "body": {"on": True, "bri": 10}},
                    {"address": "/lights/9/state", "method": "PUT", "body": {"on": True, "bri": 20}}]})
    rid = out[0]["success"]["id"]

    class Crash(BaseException):
        pass

    n = {"sent": 0}
    real = r.zb.publish
    stop = {"before-first-publish": 0, "between-publishes": 1, "after-last": 2}[crash_at]

    def publish(topic: str, payload: bytes) -> bool:
        if topic.endswith("/set"):
            if n["sent"] == stop:
                raise Crash()
            n["sent"] += 1
        return real(topic, payload)

    r.zb.publish = publish  # type: ignore[method-assign]
    if crash_at == "after-last":
        orig = r.e.fires.append

        def append(rec: Any) -> int:
            if rec.get("kind") == "result":
                raise Crash()
            return orig(rec)
        r.e.fires.append = append  # type: ignore[method-assign]
    r.zb.press(DIMMER, "on_press_release")
    with pytest.raises(Crash):
        r.e.pump()
    published = [f for f in r.zb.frames if f[0] == "in" and f[1].endswith("/set")]
    assert len(published) == stop
    intents = [x for x in r.e.fires.records if x["kind"] == "intent" and x["rule_id"] == rid]
    assert len(intents) == 1, "the intent is durable before the first publish"
    r.e.store.close()
    reopened = _reopen(sd, r.zb, 30.0, r.clock.wall())
    try:
        recs = reopened.e.fires.records
        it = [x for x in recs if x["kind"] == "intent" and x["rule_id"] == rid][0]
        assert [x for x in recs if x["kind"] == "interrupted" and x["of"] == it["seq"]], recs
        assert not [x for x in recs if x["kind"] == "result" and x["of"] == it["seq"]]
    finally:
        reopened.e.store.close()


def test_fire_records_control_no_crash(rig: Rig) -> None:
    rid = _press_rule(rig)
    rig.zb.press(DIMMER, "on_press_release")
    rig.settle(1.2)
    recs = rig.e.fires.records
    it = [x for x in recs if x["kind"] == "intent" and x["rule_id"] == rid][0]
    res = [x for x in recs if x["kind"] == "result" and x["of"] == it["seq"]]
    assert res and res[0]["actions"][0]["publish"] == "ok"
    assert not [x for x in recs if x["kind"] == "interrupted"]


# ------------------------------------------------------------------ rule loop
def test_rule_loop_is_suppressed_in_runtime_state_not_status(rig: Rig) -> None:
    r = rig
    out = r.write("POST", "/sensors", {"name": "a", "type": "CLIPGenericStatus", "modelid": "m",
                                       "manufacturername": "m", "swversion": "1", "uniqueid": "la",
                                       "state": {"status": 0}})
    a = out[0]["success"]["id"]
    rules = []
    for v, nv in ((0, 1), (1, 0)):
        out = r.write("POST", "/rules", {"name": f"loop{v}", "conditions": [
            {"address": f"/sensors/{a}/state/status", "operator": "eq", "value": str(v)},
            {"address": f"/sensors/{a}/state/lastupdated", "operator": "dx"}],
            "actions": [{"address": f"/sensors/{a}/state", "method": "PUT", "body": {"status": nv}}]})
        rules.append(out[0]["success"]["id"])
    r.write("PUT", f"/sensors/{a}/state", {"status": 0})
    assert any(k == "rule_loop" for k, _ in r.e.alerts)
    assert r.e.health()["suppressed_rules"]
    assert all(r.e.res["rules"][x]["status"] == "enabled" for x in rules)  # status untouched
    sup = r.e.health()["suppressed_rules"][0]
    assert r.e.unsuppress(sup) and not r.e.health()["suppressed_rules"]



# ------------------------------------------------------------------ more safety cases
def test_echo_folds_unrelated_reported_fields(rig: Rig) -> None:
    """An echo matching a pending {on} still folds the brightness it also reports."""
    r = rig
    r.write("PUT", "/lights/8/state", {"on": True})
    r.settle(0.5)
    bri = r.e.res["lights"]["8"]["state"]["bri"]
    r.e.expect["8"] = [(r.clock.now + 3, {"on": True})]
    r.e._light_msg(r.e.devices[LIGHT8], {"state": "ON", "brightness": bri + 7}, False)
    assert r.e.res["lights"]["8"]["state"]["bri"] == bri + 7 and not r.e.expect["8"]


def test_deferred_motion_does_not_cross_a_reconnect(tmp_path: Path) -> None:
    """A sample deferred in one baseline window is not applied after the next one (z2m-default: no
    retained light state, so the window stays open until the /get replies)."""
    r = make_rig(tmp_path / "e", profile=Z2M_DEFAULT_PROFILE)
    pid = _sid(r.e, MOTION, "presence")
    assert r.e.res["sensors"][pid]["state"]["presence"] is False
    r.zb.z2m_restart()  # opens a baseline window
    r.e.pump()
    assert r.e.window_open
    r.zb.motion(MOTION, occupancy=True)  # deferred inside the window
    r.e.pump()
    assert pid in r.e._deferred_levels
    r.zb.drop_connection()
    r.settle()
    r.zb.reconnect()
    r.settle(BASELINE_S)
    assert r.e.gate() is None
    assert r.e.res["sensors"][pid]["state"]["presence"] is False
    r.e.store.close()


def test_carried_over_light_ids_never_collide(tmp_path: Path) -> None:
    """A new light never takes an id configured for a later-visited device."""
    from hue_bridge_ui.engine.core import EngineConfig
    from tests.engine.fake_z2m import device
    a, b = "0x0000000000000001", "0x0000000000000002"
    e = Engine(EngineConfig("02A1B2C3D4E5F601", light_ids={b: "1"}), state_dir=None)
    e._devices([device("A", a, "LCA003", "light"), device("B", b, "LCA003", "light")])
    lm = e.store.meta["lightmap"]
    assert lm[b] == "1" and lm[a] != "1", lm


def test_groups_before_devices_resolve_members(tmp_path: Path) -> None:
    """Bridge/groups retained ahead of bridge/devices still yields members."""
    from hue_bridge_ui.engine.core import EngineConfig
    from tests.engine.fake_z2m import DEFAULT_DEVICES, DEFAULT_GROUPS
    e = Engine(EngineConfig("02A1B2C3D4E5F601", light_ids={LIGHT8: "8"}, group_ids={"82": "82"}), state_dir=None)
    e._groups(DEFAULT_GROUPS)
    assert e.res["groups"]["82"]["lights"] == []
    e._devices(DEFAULT_DEVICES)
    assert e.res["groups"]["82"]["lights"] == ["8"]


def test_slash_friendly_name_reports_are_ingested(tmp_path: Path) -> None:
    """a light named `room/lamp` baselines from its friendly-name topic."""
    zb = FakeBroker()
    zb.devices[0]["friendly_name"] = "room/lamp"
    r = make_rig(tmp_path / "e", zb=zb, connect=False)
    try:
        r.e.connect()
        r.e.pump()
        from hue_bridge_ui.engine.mqtt import Message
        r.e.submit(Message("zigbee2mqtt/room/lamp", b'{"state":"ON","brightness":5}'))
        r.e.pump()
        assert "8" in r.e.baselined and r.e.res["lights"]["8"]["state"]["bri"] == 5
    finally:
        r.e.store.close()


def test_late_devices_resolve_every_groups_membership() -> None:
    """bridge/devices after bridge/groups fills EVERY group, not only group 0."""
    from hue_bridge_ui.engine.core import EngineConfig
    from tests.engine.fake_z2m import DEFAULT_DEVICES
    e = Engine(EngineConfig("02A1B2C3D4E5F601", light_ids={LIGHT8: "8"}, group_ids={"82": "82", "83": "83"}),
               state_dir=None)
    m = [{"ieee_address": LIGHT8, "endpoint": 11}]
    e._groups([{"friendly_name": "a", "id": 82, "members": m}, {"friendly_name": "b", "id": 83, "members": m}])
    e._devices(DEFAULT_DEVICES)
    assert e.res["groups"]["82"]["lights"] == ["8"] and e.res["groups"]["83"]["lights"] == ["8"], e.res["groups"]


def test_publish_door_with_the_bench_base() -> None:
    """`bench/zigbee2mqtt` is a valid base; the device suffix is still enforced."""
    from hue_bridge_ui.engine.core import EngineConfig
    e = Engine(EngineConfig("02A1B2C3D4E5F601", base="bench/zigbee2mqtt"), state_dir=None)
    pub = e.publisher
    pub._is_light = lambda i: True
    assert pub._shape(f"bench/zigbee2mqtt/{LIGHT8}/set", {"state": "ON"}) is None
    assert pub._shape("bench/zigbee2mqtt/bridge/request", {"x": 1}) == "not_a_device_topic"
    assert pub._shape(f"bench/other/{LIGHT8}/set", {"state": "ON"}) == "topic_shape"
    assert pub._shape(f"bench/zigbee2mqttx/{LIGHT8}/set", {"state": "ON"}) == "topic_shape"
