"""Household rule semantics on the engine: the shapes the four bridges' rules actually use.

The rule shapes are the household's own (census: `tests/engine/household_coverage.json`), rebuilt with neutral
names and the fake's ids; nothing here is copied from a bridge export. Each case says what its expected
outcome rests on:

  * `oracle`: the same rules on the independent model (`hue_bridge_ui.sim.rules.Sim`), compared step by step;
  * `engine-defined`: no bridge can show it (an outage, a restart, a DST gap); the case pins the engine's rule.

Room scope: every case runs with a second room (light 9, group 83) the rules never name, and asserts that
room's bulb never receives a publish.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

import pytest

from hue_bridge_ui.engine.clock import VirtualClock
from hue_bridge_ui.engine.core import Engine
from hue_bridge_ui.engine.daylight import DaylightConfig, is_daylight
from hue_bridge_ui.sim.rules import Sim
from tests._fixtures import HOUSE_TZ
from tests.engine.conftest import Rig, make_rig
from tests.engine.fake_z2m import DIMMER, LIGHT8, MOTION, FakeBroker, device

OTHER = "0x0017880100000009"  # the second room's bulb (light 9, group 83): no rule names it


def _broker(profile: str = "bench") -> FakeBroker:
    zb = FakeBroker(profile=profile)
    zb.devices.append(device("Other Room Light", OTHER, "LCA003", "light"))
    zb.groups.append({"friendly_name": "Other Room", "id": 83, "members": [{"ieee_address": OTHER, "endpoint": 11}]})
    zb.__post_init__()
    return zb


def _rig(sd: Path | None, *, profile: str = "bench", grace: float = 30.0, clock: VirtualClock | None = None,
         daylight: DaylightConfig | None = None) -> Rig:
    r = make_rig(sd, zb=_broker(profile), late_grace_s=grace, clock=clock, daylight=daylight)
    assert r.e.gate() is None
    return r


@pytest.fixture
def house(tmp_path: Path) -> Iterator[Rig]:
    r = _rig(tmp_path / "e")
    yield r
    r.e.store.close()


def _sid(e: Engine, ieee: str, kind: str) -> str:
    return str(e.store.meta["sensormap"][f"{ieee}/{kind}"])


def _gid(e: Engine, zid: int) -> str:
    return str(e.store.meta["groupmap"][str(zid)])


def _id(out: Any) -> str:
    assert "success" in out[0], out
    return str(out[0]["success"]["id"])


def _mem(r: Rig, name: str) -> str:
    return _id(r.write("POST", "/sensors", {"name": name, "type": "CLIPGenericStatus", "modelid": "m",
                                            "manufacturername": "m", "swversion": "1", "uniqueid": name,
                                            "state": {"status": 0}}))


def _rule(r: Rig, name: str, conds: list[dict[str, Any]], acts: list[dict[str, Any]],
          status: str = "enabled") -> str:
    return _id(r.write("POST", "/rules", {"name": name, "status": status, "conditions": conds, "actions": acts}))


def _intents(r: Rig, rid: str) -> int:
    return sum(1 for x in r.e.fires.records if x["kind"] == "intent" and x.get("rule_id") == rid)


def _dropped(r: Rig) -> list[dict[str, Any]]:
    return [x for x in r.e.fires.records if x["kind"] == "timer_dropped"]


def _other_room_untouched(r: Rig) -> None:
    sent = [t for d, t, _ in r.zb.frames if d == "in" and OTHER in t and t.endswith("/set")]
    assert sent == [], f"a rule wrote the room it never names: {sent}"


# ------------------------------------------------------------------ the household's motion shape (census: Backyard/Middle)
def _occupancy_off_after(r: Rig, seconds: int) -> tuple[str, str, str]:
    """presence true -> room on (status 1); presence false for `seconds` -> room off (status 0)."""
    pid = _sid(r.e, MOTION, "presence")
    mem = _mem(r, "occ")
    on = _rule(r, "occ.on", [{"address": f"/sensors/{pid}/state/presence", "operator": "eq", "value": "true"},
                             {"address": f"/sensors/{pid}/state/presence", "operator": "dx"}],
               [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True, "bri": 200}},
                {"address": f"/sensors/{mem}/state", "method": "PUT", "body": {"status": 1}}])
    off = _rule(r, "occ.off", [{"address": f"/sensors/{pid}/state/presence", "operator": "eq", "value": "false"},
                               {"address": f"/sensors/{pid}/state/presence", "operator": "ddx",
                                "value": f"PT00:00:{seconds:02d}"},
                               {"address": f"/sensors/{mem}/state/status", "operator": "eq", "value": "1"}],
                [{"address": "/groups/82/action", "method": "PUT", "body": {"on": False}},
                 {"address": f"/sensors/{mem}/state", "method": "PUT", "body": {"status": 0}}])
    return mem, on, off


# ------------------------------------------------------------------ overdue occupancy timers (engine-defined)
def test_overdue_occupancy_timer_unconfirmed_motion_is_dropped(house: Rig) -> None:
    """engine-defined. The room empties, the link drops mid-countdown, someone walks back in while the engine is
    blind, the link returns inside the grace. The SML does not re-report (accessories are not retained), so the
    journaled `presence: false` is a guess: the overdue countdown must not turn an occupied room off."""
    r = house
    _, on, off = _occupancy_off_after(r, 10)
    r.zb.motion(MOTION, occupancy=True)
    r.settle(1)
    r.zb.motion(MOTION, occupancy=False)
    r.settle(5)
    assert r.zb.state[LIGHT8]["state"] == "ON"
    r.zb.drop_connection()
    r.settle(1)
    r.zb.motion(MOTION, occupancy=True)  # lost: the engine is not connected
    r.settle(8)  # the countdown comes due while the link is down
    r.zb.reconnect()
    r.settle(11)
    assert _intents(r, off) == 0, "an overdue countdown fired on a presence value nobody confirmed"
    assert r.zb.state[LIGHT8]["state"] == "ON"
    assert [x.get("reason") for x in _dropped(r)] == ["unconfirmed"]
    _other_room_untouched(r)


def test_overdue_occupancy_timer_confirmed_motion_fires_control(house: Rig) -> None:
    """Control: the same outage, but the sensor reports after reconnect that the room is still empty."""
    r = house
    _, on, off = _occupancy_off_after(r, 10)
    r.zb.motion(MOTION, occupancy=True)
    r.settle(1)
    r.zb.motion(MOTION, occupancy=False)
    r.settle(5)
    r.zb.drop_connection()
    r.settle(9)
    r.zb.reconnect()
    r.zb.motion(MOTION, occupancy=False)  # confirmed, equal to the journal: no event, the countdown stands
    r.settle(11)
    assert _intents(r, off) == 1
    assert r.zb.state[LIGHT8]["state"] == "OFF"
    assert _dropped(r) == []
    _other_room_untouched(r)


def test_overdue_occupancy_timer_new_generation_supersedes(house: Rig) -> None:
    """oracle-free but bridge-shaped: motion returns and leaves again after reconnect; only the newest
    countdown (the new generation) may fire, on its own due time, never the overdue one."""
    r = house
    _, on, off = _occupancy_off_after(r, 10)
    r.zb.motion(MOTION, occupancy=True)
    r.settle(1)
    r.zb.motion(MOTION, occupancy=False)
    r.settle(5)
    r.zb.drop_connection()
    r.settle(9)
    r.zb.reconnect()
    r.zb.motion(MOTION, occupancy=True)  # a new generation: presence changed after the outage
    r.settle(11)
    assert _intents(r, off) == 0
    r.zb.motion(MOTION, occupancy=False)
    r.settle(9.5)
    assert _intents(r, off) == 0, "fired before the new generation's due time"
    r.settle(1)
    assert _intents(r, off) == 1
    assert r.zb.state[LIGHT8]["state"] == "OFF"
    _other_room_untouched(r)


def test_overdue_timer_after_manual_override_is_dropped(house: Rig) -> None:
    """engine-defined. A memory countdown (the household's `status ddx`) comes due while the link is down; during
    the outage someone changed the room by hand. The late firing would undo a change the engine never saw."""
    r = house
    sw = _sid(r.e, DIMMER, "switch")
    mem = _mem(r, "cd")
    _rule(r, "press", [{"address": f"/sensors/{sw}/state/buttonevent", "operator": "eq", "value": "1002"},
                       {"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}],
          [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True, "bri": 200}},
           {"address": f"/sensors/{mem}/state", "method": "PUT", "body": {"status": 1}}])
    off = _rule(r, "cd.off", [{"address": f"/sensors/{mem}/state/status", "operator": "eq", "value": "1"},
                              {"address": f"/sensors/{mem}/state/lastupdated", "operator": "ddx",
                               "value": "PT00:00:10"}],
                [{"address": "/groups/82/action", "method": "PUT", "body": {"on": False}}])
    r.zb.press(DIMMER, "on_press_release")
    r.settle(5)
    r.zb.drop_connection()
    r.settle(1)
    r.zb.wall_switch(LIGHT8, brightness=60)  # the app/hand change, unseen: the link is down
    r.settle(7)
    r.zb.reconnect()  # bench: the retained bulb state re-baselines the light at once
    r.settle(11)
    assert _intents(r, off) == 0
    assert r.zb.state[LIGHT8]["state"] == "ON" and r.zb.state[LIGHT8]["brightness"] == 60
    assert [x.get("reason") for x in _dropped(r)] == ["manual_override"]
    _other_room_untouched(r)


def test_overdue_timer_without_manual_change_fires_control(house: Rig) -> None:
    r = house
    sw = _sid(r.e, DIMMER, "switch")
    mem = _mem(r, "cd")
    _rule(r, "press", [{"address": f"/sensors/{sw}/state/buttonevent", "operator": "eq", "value": "1002"},
                       {"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}],
          [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True, "bri": 200}},
           {"address": f"/sensors/{mem}/state", "method": "PUT", "body": {"status": 1}}])
    off = _rule(r, "cd.off", [{"address": f"/sensors/{mem}/state/status", "operator": "eq", "value": "1"},
                              {"address": f"/sensors/{mem}/state/lastupdated", "operator": "ddx",
                               "value": "PT00:00:10"}],
                [{"address": "/groups/82/action", "method": "PUT", "body": {"on": False}}])
    r.zb.press(DIMMER, "on_press_release")
    r.settle(5)
    r.zb.drop_connection()
    r.settle(8)
    r.zb.reconnect()
    r.settle(11)
    assert _intents(r, off) == 1
    assert r.zb.state[LIGHT8]["state"] == "OFF"
    _other_room_untouched(r)


def test_countdown_due_after_reconnect_fires_on_a_quiet_sensor(house: Rig) -> None:
    """engine-defined. Only an OVERDUE countdown is vetoed. One that comes due after the gate
    reopened fires even though the motion sensor has not reported since (a quiet room's sensor may stay silent)."""
    r = house
    _, on, off = _occupancy_off_after(r, 10)
    r.zb.motion(MOTION, occupancy=True)
    r.settle(1)
    r.zb.motion(MOTION, occupancy=False)
    r.settle(1)
    r.zb.drop_connection()
    r.settle(1)
    r.zb.reconnect()  # bench: lights retained, the gate reopens at once; the sensor stays silent
    r.settle(12)
    assert _dropped(r) == []
    assert _intents(r, off) == 1
    assert r.zb.state[LIGHT8]["state"] == "OFF"
    _other_room_untouched(r)


def test_overdue_timer_manual_change_in_a_later_partial_report_is_dropped(tmp_path: Path) -> None:
    """engine-defined. After reconnect the light first reports a field that did not change,
    then, with the gate still shut (another light not baselined yet), the field the person changed. The second
    report still vetoes the overdue countdown."""
    r = _rig(tmp_path / "e", profile="z2m-default", grace=60)
    try:
        sw = _sid(r.e, DIMMER, "switch")
        mem = _mem(r, "cd")
        _rule(r, "press", [{"address": f"/sensors/{sw}/state/buttonevent", "operator": "eq", "value": "1002"},
                           {"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}],
              [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True, "bri": 200}},
               {"address": f"/sensors/{mem}/state", "method": "PUT", "body": {"status": 1}}])
        off = _rule(r, "cd.off", [{"address": f"/sensors/{mem}/state/status", "operator": "eq", "value": "1"},
                                  {"address": f"/sensors/{mem}/state/lastupdated", "operator": "ddx",
                                   "value": "PT00:00:10"}],
                    [{"address": "/groups/82/action", "method": "PUT", "body": {"on": False}}])
        r.zb.press(DIMMER, "on_press_release")
        r.settle(5)
        assert r.zb.state[LIGHT8]["state"] == "ON"
        r.zb.drop_connection()
        r.settle(1)
        r.zb.wall_switch(LIGHT8, brightness=60)  # unseen: the link is down
        r.settle(7)
        r.zb.no_get = {LIGHT8, OTHER}  # nothing retained, no GET answer: the window stays open its full length
        r.zb.reconnect()
        r.zb._deliver(LIGHT8, {"color_temp": 366})  # unchanged: baselines light 8
        r.settle(1)
        assert r.e.gate() is not None
        r.zb._deliver(LIGHT8, {"brightness": 60})  # the hand change, reported while the gate is still shut
        r.settle(11)
        assert r.e.gate() is None
        assert _intents(r, off) == 0
        assert r.zb.state[LIGHT8]["state"] == "ON" and r.zb.state[LIGHT8]["brightness"] == 60
        assert [x.get("reason") for x in _dropped(r)] == ["manual_override"]
        _other_room_untouched(r)
    finally:
        r.e.store.close()



def test_overdue_timer_manual_change_queued_behind_the_closing_report_is_dropped(tmp_path: Path) -> None:
    """engine-defined. The last light's first report (unchanged) closes the window; its next
    report, already in the same queue batch, carries the hand change. The overdue countdown is still vetoed."""
    r = _rig(tmp_path / "e", profile="z2m-default", grace=60)
    try:
        sw = _sid(r.e, DIMMER, "switch")
        mem = _mem(r, "cd")
        _rule(r, "press", [{"address": f"/sensors/{sw}/state/buttonevent", "operator": "eq", "value": "1002"},
                           {"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}],
              [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True, "bri": 200}},
               {"address": f"/sensors/{mem}/state", "method": "PUT", "body": {"status": 1}}])
        off = _rule(r, "cd.off", [{"address": f"/sensors/{mem}/state/status", "operator": "eq", "value": "1"},
                                  {"address": f"/sensors/{mem}/state/lastupdated", "operator": "ddx",
                                   "value": "PT00:00:10"}],
                    [{"address": "/groups/82/action", "method": "PUT", "body": {"on": False}}])
        r.zb.press(DIMMER, "on_press_release")
        r.settle(5)
        r.zb.drop_connection()
        r.settle(1)
        r.zb.wall_switch(LIGHT8, brightness=60)  # unseen: the link is down
        r.settle(7)
        others = [str(r.e._ieee_of(lid)) for lid in r.e.res["lights"] if r.e._ieee_of(lid) != LIGHT8]
        r.zb.no_get = {LIGHT8, *others}  # nothing retained, no GET answer: only the reports below baseline
        r.zb.reconnect()
        for ieee in others:
            r.zb._deliver(ieee, dict(r.zb.state[ieee]))  # every other light baselines first
        r.settle(1)
        assert r.e.gate() is not None
        r.zb._deliver(LIGHT8, {"color_temp": 366})  # unchanged: closes the window
        r.zb._deliver(LIGHT8, {"brightness": 60})  # the hand change, same batch
        r.e.pump()
        r.e.tick()
        assert r.e.gate() is None
        r.settle(5)
        assert _intents(r, off) == 0
        assert r.zb.state[LIGHT8]["state"] == "ON" and r.zb.state[LIGHT8]["brightness"] == 60
        assert [x.get("reason") for x in _dropped(r)] == ["manual_override"]
        _other_room_untouched(r)
    finally:
        r.e.store.close()

# ------------------------------------------------------------------ the oracle: the same rules on hue_bridge_ui.sim.rules
class _Oracle(Sim):
    """The independent model, plus the one bridge write it lacks: `PUT /scenes/<id> {"storelightstate": true}`,
    which captures each scene light's current `on`/`bri` (Hue v1 scenes reference; written here, not taken from
    the engine)."""

    def _apply(self, address: str, body: dict[str, Any]) -> set[Any]:
        p = address.strip("/").split("/")
        if p[0] == "scenes" and len(p) == 2:
            if body.get("storelightstate"):
                lights = (self.dump.get("scenes", {}).get(p[1]) or {}).get("lights", [])
                self.lightstates[p[1]] = {lid: {k: v for k, v in self.dump["lights"][lid]["state"].items()
                                                if k in ("on", "bri")} for lid in lights if lid in self.dump["lights"]}
            return set()
        return super()._apply(address, body)


class Both:
    """One stimulus, two worlds: the engine through fake Z2M (the physical path) and the oracle through `ext_set`."""

    def __init__(self, r: Rig) -> None:
        e = r.e
        self.r = r
        self.pid = _sid(e, MOTION, "presence")
        self.sw = _sid(e, DIMMER, "switch")
        dump = json.loads(json.dumps({
            "config": {"localtime": e.localtime()},
            "lights": {lid: {"state": dict(x["state"])} for lid, x in e.res["lights"].items()},
            "groups": {gid: {"lights": list(g.get("lights", []))} for gid, g in e.res["groups"].items()},
            "sensors": e.res["sensors"],
            "rules": {rid: {k: v for k, v in x.items() if not k.startswith("_")} for rid, x in e.res["rules"].items()},
            "scenes": {sid: {"lights": list(x.get("lights", []))} for sid, x in e.res["scenes"].items()}}))
        self.sim = _Oracle(dump=dump, lightstates=json.loads(json.dumps(e.res["_lightstates"])))
        self.e0, self.t0 = len(e.fired), r.clock.now

    def pir(self, v: bool) -> None:
        self.r.zb.motion(MOTION, occupancy=v)
        self.r.settle()
        self.sim.ext_set(self.pid, {"presence": v})

    def press(self) -> None:
        self.r.zb.press(DIMMER, "on_press_release")
        self.r.settle()
        self.sim.ext_set(self.sw, {"buttonevent": 1002})

    def app(self, **st: Any) -> None:
        """Another app changes light 8 (the bulb reports it; on the model it is an outside write)."""
        z = {{"bri": "brightness"}.get(k, k): v for k, v in st.items()}
        self.r.zb.wall_switch(LIGHT8, **z)
        self.r.settle()
        self.sim._evaluate(self.sim._apply("/lights/8/state", dict(st)))

    def put(self, path: str, body: dict[str, Any]) -> None:
        self.r.write("PUT", path, body)
        self.sim._evaluate(self.sim._apply(path, dict(body)))

    def wait(self, s: float) -> None:
        self.r.settle(s)
        self.sim.advance(s)

    def fired(self) -> list[str]:
        eng = [(round(t - self.t0, 1), rid) for t, rid in self.r.e.fired[self.e0:]]
        mod = [(round(t, 1), rid) for t, rid in self.sim.fired]
        assert [x[1] for x in eng] == [x[1] for x in mod], (eng, mod)
        assert all(abs(a[0] - b[0]) <= 0.2 for a, b in zip(eng, mod, strict=True)), (eng, mod)
        return [x[1] for x in eng]

    def check(self, *mems: str) -> None:
        self.fired()
        for lid in self.r.e.res["lights"]:
            es, ms = self.r.e.res["lights"][lid]["state"], self.sim.dump["lights"][lid]["state"]
            assert (es.get("on"), es.get("bri")) == (ms.get("on"), ms.get("bri")), (lid, es, ms)
        for m in mems:
            assert self.r.e.res["sensors"][m]["state"]["status"] == self.sim.dump["sensors"][m]["state"]["status"], m

    def l8(self) -> tuple[Any, Any]:
        st = self.r.e.res["lights"]["8"]["state"]
        return st.get("on"), st.get("bri")


def _scene(r: Rig, name: str, lights: dict[str, dict[str, Any]]) -> str:
    return _id(r.write("POST", "/scenes", {"name": name, "lights": list(lights), "lightstates": lights}))


def _household_motion(r: Rig, *, dark_gate: str | None = None) -> dict[str, str]:
    """The Backyard/Middle motion shape (on / dim with a stored scene / restore on group 0 / finalize / arm)."""
    pid = _sid(r.e, MOTION, "presence")
    mem = _mem(r, "motion.state")
    s_on = _scene(r, "on", {"8": {"on": True, "bri": 200}})
    s_store = _scene(r, "restore", {"8": {"on": True, "bri": 1}})
    p = f"/sensors/{pid}/state/presence"
    st = f"/sensors/{mem}/state"
    gate = [] if dark_gate is None else [{"address": dark_gate, "operator": "eq", "value": "false"}]
    ids = {"mem": mem, "scene": s_store}
    ids["on"] = _rule(r, "m.on", [{"address": p, "operator": "eq", "value": "true"}, {"address": p, "operator": "dx"},
                                  {"address": f"{st}/status", "operator": "lt", "value": "1"}, *gate],
                      [{"address": "/groups/82/action", "method": "PUT", "body": {"scene": s_on}},
                       {"address": st, "method": "PUT", "body": {"status": 1}}])
    ids["dim"] = _rule(r, "m.dim", [{"address": p, "operator": "eq", "value": "false"},
                                    {"address": p, "operator": "ddx", "value": "PT00:00:20"},
                                    {"address": f"{st}/status", "operator": "eq", "value": "1"}],
                       [{"address": f"/scenes/{s_store}", "method": "PUT", "body": {"storelightstate": True}},
                        {"address": "/groups/82/action", "method": "PUT", "body": {"bri_inc": -127}},
                        {"address": st, "method": "PUT", "body": {"status": 2}}])
    ids["restore"] = _rule(r, "m.restore", [{"address": p, "operator": "eq", "value": "true"},
                                            {"address": p, "operator": "dx"},
                                            {"address": f"{st}/status", "operator": "gt", "value": "1"}],
                           [{"address": "/groups/0/action", "method": "PUT", "body": {"scene": s_store}},
                            {"address": st, "method": "PUT", "body": {"status": 1}}])
    ids["final"] = _rule(r, "m.final", [{"address": p, "operator": "eq", "value": "false"},
                                        {"address": f"{st}/status", "operator": "ddx", "value": "PT00:00:10"},
                                        {"address": f"{st}/status", "operator": "gt", "value": "1"}],
                         [{"address": "/groups/82/action", "method": "PUT", "body": {"on": False}},
                          {"address": st, "method": "PUT", "body": {"status": 0}}])
    ids["arm"] = _rule(r, "m.arm", [{"address": "/groups/82/state/any_on", "operator": "eq", "value": "false"},
                                    {"address": p, "operator": "eq", "value": "false"}],
                       [{"address": st, "method": "PUT", "body": {"status": 0}}])
    return ids


def test_household_motion_state_machine_matches_oracle(house: Rig) -> None:
    """oracle. on -> dim (stores the scene) -> back in (restores it on group 0) -> dim -> finalize off."""
    r = house
    ids = _household_motion(r)
    b = Both(r)
    mem = ids["mem"]
    b.pir(True)
    b.check(mem)
    assert b.l8() == (True, 200) and b.fired() == [ids["on"]]
    b.pir(False)
    b.wait(19.5)
    b.check(mem)
    assert b.l8() == (True, 200), "dimmed before the ddx came due"
    b.wait(1)
    b.check(mem)
    assert b.l8() == (True, 73) and b.fired()[-1] == ids["dim"]
    b.wait(5)
    b.pir(True)
    b.check(mem)
    assert b.l8() == (True, 200) and b.fired()[-1] == ids["restore"]
    b.pir(False)
    b.wait(31)
    b.check(mem)
    assert b.l8() == (False, 73) and b.fired()[-3:] == [ids["dim"], ids["final"], ids["arm"]]
    assert r.e.res["sensors"][mem]["state"]["status"] == 0
    _other_room_untouched(r)


def test_scene_restore_after_intervening_app_change_matches_oracle(house: Rig) -> None:
    """oracle. Dimmed, then another app sets the room by hand; walking back in restores the state STORED at dim
    time (the app change is overwritten: that is what the household's restore rule says)."""
    r = house
    ids = _household_motion(r)
    b = Both(r)
    b.pir(True)
    b.pir(False)
    b.wait(20.5)
    assert b.l8() == (True, 73)
    b.app(bri=150)
    b.check(ids["mem"])
    assert b.l8() == (True, 150)
    b.pir(True)
    b.check(ids["mem"])
    assert b.l8() == (True, 200) and b.fired()[-1] == ids["restore"]
    assert r.e.res["_lightstates"][ids["scene"]]["8"]["bri"] == 200
    _other_room_untouched(r)


def test_cold_start_never_updated_dx_ddx_stable_match_oracle(house: Rig) -> None:
    """oracle (model-only: no bridge measurement of `lastupdated: none`). Rules on a memory sensor nobody has
    written: no `dx`, no `ddx` countdown, and `stable` is false (no change time), until the first write."""
    r = house
    mem = _mem(r, "never")
    other = _mem(r, "out")
    lu = f"/sensors/{mem}/state/lastupdated"
    out = f"/sensors/{other}/state"
    dx = _rule(r, "dx", [{"address": lu, "operator": "dx"}], [{"address": out, "method": "PUT", "body": {"status": 1}}])
    ddx = _rule(r, "ddx", [{"address": lu, "operator": "ddx", "value": "PT00:00:05"}],
                [{"address": out, "method": "PUT", "body": {"status": 2}}])
    stable = _rule(r, "stable", [{"address": f"/sensors/{_sid(r.e, DIMMER, 'switch')}/state/lastupdated",
                                  "operator": "dx"}, {"address": lu, "operator": "stable", "value": "PT00:00:05"}],
                   [{"address": out, "method": "PUT", "body": {"status": 3}}])
    b = Both(r)
    b.wait(30)
    b.press()
    b.check(mem, other)
    assert b.fired() == [], "a never-updated attribute triggered a rule"
    b.put(f"/sensors/{mem}/state", {"status": 0})  # the first write: same value, but lastupdated changes
    b.check(mem, other)
    assert b.fired() == [dx]
    b.wait(5.5)
    b.check(mem, other)
    assert b.fired() == [dx, ddx]
    b.press()
    b.check(mem, other)
    assert b.fired() == [dx, ddx, stable]
    _other_room_untouched(r)


@pytest.mark.parametrize("status", ["disabled", "resourcedeleted"])
def test_disabled_and_deleted_rules_never_fire_match_oracle(house: Rig, status: str) -> None:
    """oracle. The household keeps 254 `disabled` and 51 `resourcedeleted` rules: none may run, timers included."""
    r = house
    mem = _mem(r, "m")
    sw = _sid(r.e, DIMMER, "switch")
    press = [{"address": f"/sensors/{sw}/state/buttonevent", "operator": "eq", "value": "1002"},
             {"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}]
    _rule(r, "off-dx", press, [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True}}], status)
    _rule(r, "off-ddx", [{"address": f"/sensors/{sw}/state/lastupdated", "operator": "ddx", "value": "PT00:00:02"}],
          [{"address": f"/sensors/{mem}/state", "method": "PUT", "body": {"status": 5}}], status)
    live = _rule(r, "live", press, [{"address": f"/sensors/{mem}/state", "method": "PUT", "body": {"status": 1}}])
    b = Both(r)
    b.press()
    b.wait(3)
    b.check(mem)
    assert b.fired() == [live] and b.l8() == (False, r.e.res["lights"]["8"]["state"].get("bri"))
    _other_room_untouched(r)


def test_rule_naming_a_deleted_sensor_is_inert_matches_oracle(house: Rig) -> None:
    """oracle. 86 household conditions name a sensor that no longer exists: such a rule never fires."""
    r = house
    mem = _mem(r, "m")
    gone = _mem(r, "gone")
    rid = _rule(r, "dangling", [{"address": f"/sensors/{gone}/state/lastupdated", "operator": "dx"},
                                {"address": f"/sensors/{mem}/state/status", "operator": "eq", "value": "1"}],
                [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True}}])
    r.write("DELETE", f"/sensors/{gone}")
    b = Both(r)
    b.put(f"/sensors/{mem}/state", {"status": 1})
    b.wait(1)
    b.check(mem)
    assert rid not in b.fired()


# ------------------------------------------------------------------ divergent / model-only / unsupported, pinned
def test_stable_is_a_guard_on_the_engine_and_a_trigger_in_the_model(house: Rig) -> None:
    """DIVERGENT, no bridge evidence. The household's 124 `stable` conditions read a switch's `lastupdated` next
    to `any_on` and a memory status. The engine evaluates `stable` only when a named attribute changes;
    the model ALSO fires it from a timer (its docstring calls that a modelling choice). Pinned both ways so the
    disagreement stays visible until a bridge probe decides it."""
    r = house
    mem = _mem(r, "m")
    sw = _sid(r.e, DIMMER, "switch")
    _rule(r, "press", [{"address": f"/sensors/{sw}/state/buttonevent", "operator": "eq", "value": "1002"},
                       {"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}],
          [{"address": f"/sensors/{mem}/state", "method": "PUT", "body": {"status": 1}}])
    st = _rule(r, "quiet", [{"address": "/groups/82/state/any_on", "operator": "eq", "value": "false"},
                            {"address": f"/sensors/{mem}/state/status", "operator": "eq", "value": "1"},
                            {"address": f"/sensors/{sw}/state/lastupdated", "operator": "stable",
                             "value": "PT00:00:05"}],
               [{"address": f"/sensors/{mem}/state", "method": "PUT", "body": {"status": 0}}])
    b = Both(r)
    b.press()
    b.wait(6)
    eng = [rid for _, rid in r.e.fired[b.e0:]]
    mod = [rid for _, rid in b.sim.fired]
    assert st not in eng and r.e.res["sensors"][mem]["state"]["status"] == 1
    assert st in mod and b.sim.dump["sensors"][mem]["state"]["status"] == 0


def test_scene_with_bri_and_on_in_one_action_matches_oracle(house: Rig) -> None:
    """model-only (11 household actions). Both implementations apply the scene's lightstates and drop the `bri`/`on`
    beside it. No bridge measurement of the combination exists; the label is not parity."""
    r = house
    s = _scene(r, "s", {"8": {"on": True, "bri": 90}})
    sw = _sid(r.e, DIMMER, "switch")
    _rule(r, "combo", [{"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}],
          [{"address": "/groups/82/action", "method": "PUT", "body": {"scene": s, "on": True, "bri": 254}}])
    b = Both(r)
    b.press()
    b.check()
    assert b.l8() == (True, 90)
    _other_room_untouched(r)


def test_scene_recall_applies_only_group_members_model_divergent(house: Rig) -> None:
    """engine-defined (the spec calls it bridge behaviour; never measured). A scene holding a light
    outside the recalled group sets only the group's members on the engine; the model sets every scene light.
    Household impact: none (see `test_household_scene_recalls_stay_inside_their_group`)."""
    r = house
    other = r.e._light_id(OTHER)
    assert other is not None
    s = _scene(r, "wide", {"8": {"on": True, "bri": 90}, other: {"on": True, "bri": 90}})
    sw = _sid(r.e, DIMMER, "switch")
    _rule(r, "recall", [{"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}],
          [{"address": "/groups/82/action", "method": "PUT", "body": {"scene": s}}])
    b = Both(r)
    b.press()
    assert b.l8() == (True, 90)
    assert r.e.res["lights"][other]["state"]["on"] is False
    assert b.sim.dump["lights"][other]["state"]["on"] is True  # the model's divergence, pinned
    _other_room_untouched(r)


def test_household_scene_recalls_stay_inside_their_group() -> None:
    """Fixture fact: across the four bridges no rule recalls a scene with a light outside the recalled group, so the
    divergence above changes nothing in this household."""
    from tests.engine.household_census import BRIDGES, FIXTURES
    total = outside = 0
    for ip in BRIDGES:
        d = json.loads((FIXTURES / ip / "v1_full.json").read_text(encoding="utf-8"))
        for rule in d["rules"].values():
            for a in rule.get("actions") or []:
                p = a["address"].strip("/").split("/")
                if p[0] != "groups" or "scene" not in (a.get("body") or {}):
                    continue
                total += 1
                sc = d.get("scenes", {}).get(a["body"]["scene"])
                members = set(d["lights"]) if p[1] == "0" else set(d["groups"].get(p[1], {}).get("lights", []))
                outside += bool(sc and set(sc.get("lights", [])) - members)
    assert total == 334 and outside == 0, (total, outside)


def test_schedule_action_is_refused_and_the_rest_of_the_rule_runs(house: Rig) -> None:
    """An action naming a schedule the store does not hold (never imported, or deleted) is refused through the
    write door (error 3) and the rule's other actions still run; recorded in the fire log. The household's 106
    actions on imported timers run: tests/engine/test_timer_schedules.py."""
    r = house
    sw = _sid(r.e, DIMMER, "switch")
    rid = _rule(r, "anim", [{"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}],
                [{"address": "/schedules/2", "method": "PUT", "body": {"status": "enabled"}},
                 {"address": "/groups/82/action", "method": "PUT", "body": {"on": True, "bri": 140}}])
    r.zb.press(DIMMER, "on_press_release")
    r.settle(0.5)
    res = [x for x in r.e.fires.records if x["kind"] == "result"][-1]
    assert [a["publish"] for a in res["actions"]][0] == "refused:3"
    assert r.zb.state[LIGHT8]["state"] == "ON" and _intents(r, rid) == 1


def test_timer_schedule_create_is_refused(house: Rig) -> None:
    """A client cannot CREATE a schedule: the household's 94 timers arrive through the importer and run
    (tests/engine/test_timer_schedules.py)."""
    mem = _mem(house, "m")
    out = house.write("POST", "/schedules", {"name": "t", "time": "PT00:00:06", "status": "disabled",
                                             "autodelete": False, "command": {
                                                 "address": f"/api/{house.web_user}/sensors/{mem}/state",
                                                 "method": "PUT", "body": {"status": 2}}})
    assert out[0]["error"]["type"] == 4


def test_rotary_conditions_are_inert(house: Rig) -> None:
    """UNSUPPORTED (78 household conditions on two ZLLRelativeRotary dials): the engine has no rotary producer and a
    client cannot create one, so `expectedrotation` conditions can never be true."""
    out = house.write("POST", "/sensors", {"name": "dial", "type": "ZLLRelativeRotary", "modelid": "RDM002",
                                           "manufacturername": "m", "swversion": "1", "uniqueid": "dial"})
    assert out[0]["error"]["type"] == 7
    assert not any(s.get("type") == "ZLLRelativeRotary" for s in house.e.res["sensors"].values())


# ------------------------------------------------------------------ time: midnight, DST, daylight
def test_in_window_crossing_midnight_matches_oracle(house: Rig) -> None:
    """bridge-measured (the weekday mask is tested against the day the interval STARTED: measured on a bridge, 2026-11-01 00:03). A Saturday-night window still holds at 00:00:05 Sunday; a Sunday-only mask does not."""
    r = house
    target = datetime(2026, 10, 31, 23, 59, 50)  # a Saturday
    r.clock.t0 = target - timedelta(seconds=r.clock.now)
    mem = _mem(r, "m")
    sw = _sid(r.e, DIMMER, "switch")
    press = [{"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}]
    sat = _rule(r, "sat", [*press, {"address": "/config/localtime", "operator": "in", "value": "W2/T22:00:00/T06:00:00"}],
                [{"address": f"/sensors/{mem}/state", "method": "PUT", "body": {"status": 1}}])
    sun = _rule(r, "sun", [*press, {"address": "/config/localtime", "operator": "in", "value": "W1/T22:00:00/T06:00:00"}],
                [{"address": f"/sensors/{mem}/state", "method": "PUT", "body": {"status": 2}}])
    b = Both(r)
    b.sim.t0, b.sim.now = target - timedelta(seconds=0), 0.0
    b.t0 = r.clock.now
    b.wait(5)
    b.press()  # 23:59:55 Saturday
    b.wait(10)
    b.press()  # 00:00:05 Sunday, inside the window that started Saturday
    b.check(mem)
    assert b.fired() == [sat, sat]
    assert sun not in b.fired()


class ZoneClock(VirtualClock):
    """A virtual clock whose local time follows the zone's DST rules (VirtualClock's local time is naive)."""

    def localtime(self) -> datetime:
        return datetime.fromtimestamp(self.wall(), ZoneInfo(self.tz)).replace(tzinfo=None, microsecond=0)


def _long_wait(r: Rig, seconds: float, step: float = 1.0) -> None:
    end = r.clock.now + seconds
    while r.clock.now < end - 1e-9:
        r.clock.now = min(end, r.clock.now + step)
        r.e.pump()
        r.e.tick()


def test_ddx_across_dst_fall_back_runs_on_elapsed_time(tmp_path: Path) -> None:
    """engine-defined (no bridge oracle). A one-hour countdown armed at 01:30 PDT on the fall-back night fires after
    3600 real seconds, at the REPEATED 01:30 (PST); local-clock arithmetic would say 02:30."""
    r = _rig(tmp_path / "e", clock=ZoneClock(datetime(2026, 11, 1, 1, 29, 50), tz=HOUSE_TZ))
    try:
        mem, out = _mem(r, "m"), _mem(r, "o")
        rid = _rule(r, "hour", [{"address": f"/sensors/{mem}/state/status", "operator": "eq", "value": "1"},
                                {"address": f"/sensors/{mem}/state/lastupdated", "operator": "ddx",
                                 "value": "PT01:00:00"}],
                    [{"address": f"/sensors/{out}/state", "method": "PUT", "body": {"status": 1}}])
        _long_wait(r, 30 - (r.clock.now % 1))
        r.write("PUT", f"/sensors/{mem}/state", {"status": 1})
        armed_local = r.e.localtime()
        _long_wait(r, 3599)
        assert _intents(r, rid) == 0
        _long_wait(r, 2)
        assert _intents(r, rid) == 1
        fired_local = r.e.res["rules"][rid]["lasttriggered"]
        assert armed_local[11:16] == fired_local[11:16] == "01:30", (armed_local, fired_local)
    finally:
        r.e.store.close()


@pytest.mark.parametrize("day,fires", [(8, False), (9, True)], ids=["spring-forward-gap", "next-day-control"])
def test_in_window_inside_the_spring_forward_gap_never_holds(tmp_path: Path, day: int, fires: bool) -> None:
    """engine-defined. `in T02:00:00/T02:59:59` reads the local wall clock: on 2026-03-08 that hour does not exist,
    so a press at the instant the clock jumps 01:59:59 -> 03:00:00 never matches; the next night it does."""
    r = _rig(tmp_path / "e", clock=ZoneClock(datetime(2026, 3, day, 1, 59, 30), tz=HOUSE_TZ))
    try:
        mem = _mem(r, "m")
        sw = _sid(r.e, DIMMER, "switch")
        rid = _rule(r, "gap", [{"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"},
                               {"address": "/config/localtime", "operator": "in", "value": "T02:00:00/T02:59:59"}],
                    [{"address": f"/sensors/{mem}/state", "method": "PUT", "body": {"status": 1}}])
        seen = set()
        for _ in range(8):
            _long_wait(r, 10)
            seen.add(r.e.localtime()[11:13])
            r.zb.press(DIMMER, "on_press_release")
            r.settle()
        assert ("02" in seen) == fires and ("03" in seen) != fires
        assert (_intents(r, rid) > 0) == fires
    finally:
        r.e.store.close()


def test_daylight_unconfigured_keeps_the_household_motion_rule_off(tmp_path: Path) -> None:
    """model-only (an unconfigured bridge reports `daylight: null`; both implementations read null as not
    `false`). The Middle motion rule gates on `daylight eq false`: with no location it never fires."""
    r = _rig(tmp_path / "e", daylight=DaylightConfig(sensor_id="90"))
    try:
        ids = _household_motion(r, dark_gate="/sensors/90/state/daylight")
        assert r.e.res["sensors"]["90"]["state"]["daylight"] is None
        r.zb.motion(MOTION, occupancy=True)
        r.settle(1)
        assert _intents(r, ids["on"]) == 0 and r.zb.state[LIGHT8]["state"] == "OFF"
        _other_room_untouched(r)
    finally:
        r.e.store.close()


def test_daylight_configured_gates_the_household_motion_rule_at_sunset(tmp_path: Path) -> None:
    """unverified against a bridge (NOAA approximation). Before sunset - 30 min the motion rule is gated
    off; once the Daylight sensor flips (a live edge), the same motion turns the room on."""
    sf = DaylightConfig(37.7749, -122.4194, 30, -30, sensor_id="90")
    zone = ZoneInfo("America/Los_Angeles")
    t = datetime(2026, 11, 2, 12, 0, tzinfo=zone).astimezone(UTC)
    while is_daylight(t, sf)[0]:  # the producer's own next day->night boundary, to the minute
        t += timedelta(minutes=1)
    edge_local = t.astimezone(zone).replace(tzinfo=None)
    r = _rig(tmp_path / "e", clock=ZoneClock(edge_local - timedelta(seconds=100), tz=HOUSE_TZ), daylight=sf)
    try:
        ids = _household_motion(r, dark_gate="/sensors/90/state/daylight")
        assert r.e.res["sensors"]["90"]["state"]["daylight"] is True
        r.zb.motion(MOTION, occupancy=True)
        r.settle(1)
        r.zb.motion(MOTION, occupancy=False)
        r.settle(1)
        assert _intents(r, ids["on"]) == 0
        r.settle(100)  # across the boundary (within the last minute before `edge_local`)
        assert r.e.res["sensors"]["90"]["state"]["daylight"] is False
        r.zb.motion(MOTION, occupancy=True)
        r.settle(1)
        assert _intents(r, ids["on"]) == 1 and r.zb.state[LIGHT8]["state"] == "ON"
        _other_room_untouched(r)
    finally:
        r.e.store.close()


# ------------------------------------------------------------------ census shapes, one at a time, vs the oracle
_GROUP_BODIES: dict[str, dict[str, Any]] = {  # every `act PUT /groups/*/action` body shape in the census except `scene` (cases above)
    "bri+on": {"on": True, "bri": 120},
    "bri+on+xy": {"on": True, "bri": 120, "xy": [0.3, 0.3]},
    "bri+on+transitiontime+xy": {"on": True, "bri": 120, "xy": [0.3, 0.3], "transitiontime": 7},
    "bri_inc": {"bri_inc": -50},
    "bri_inc+transitiontime": {"bri_inc": -50, "transitiontime": 7},
    "on": {"on": False},
    "on+transitiontime": {"on": False, "transitiontime": 7},
    "transitiontime+xy": {"xy": [0.3, 0.3], "transitiontime": 7},
}


@pytest.mark.parametrize("shape", sorted(_GROUP_BODIES))
def test_group_action_body_shape_matches_oracle(house: Rig, shape: str) -> None:
    """oracle (model-only: the model applies at once; `transitiontime` reaches the bulb as Z2M `transition`, which
    no bridge comparison covers). A button press runs one group action of each household body shape; light 8's
    on/bri (and xy where set) agree with the model."""
    r = house
    sw = _sid(r.e, DIMMER, "switch")
    body = _GROUP_BODIES[shape]
    rid = _rule(r, shape, [{"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}],
                [{"address": "/groups/82/action", "method": "PUT", "body": body}])
    b = Both(r)
    b.put("/groups/82/action", {"on": True, "bri": 200})
    n0 = len(r.zb.frames)
    b.press()
    b.wait(1)
    b.check()
    assert b.fired() == [rid]
    if "xy" in body:
        assert r.e.res["lights"]["8"]["state"]["xy"] == b.sim.dump["lights"]["8"]["state"]["xy"] == body["xy"]
    sets = [p for d, t, p in r.zb.frames[n0:] if d == "in" and t.endswith("/set")]
    assert sets, "the rule's group action published nothing"
    want = 0.4 if "transitiontime" not in body else body["transitiontime"] / 10  # ds -> s; absent = 0.4 s, the bridge default
    assert all(p.get("transition") == want for p in sets), sets
    _other_room_untouched(r)


def test_status_gt_lt_and_status_ddx_match_oracle(house: Rig) -> None:
    """oracle. The household's memory ladder: `status lt`/`gt` guards and a `status ddx` countdown. A write that
    keeps the value does not restart `status ddx` (`status dx` needs a value change, measured on a bridge 2026-10-31)."""
    r = house
    mem, out = _mem(r, "ladder"), _mem(r, "out")
    st = f"/sensors/{mem}/state"
    lo = _rule(r, "lo", [{"address": f"{st}/lastupdated", "operator": "dx"},
                         {"address": f"{st}/status", "operator": "lt", "value": "2"}],
               [{"address": f"/sensors/{out}/state", "method": "PUT", "body": {"status": 1}}])
    hi = _rule(r, "hi", [{"address": f"{st}/lastupdated", "operator": "dx"},
                         {"address": f"{st}/status", "operator": "gt", "value": "1"}],
               [{"address": f"/sensors/{out}/state", "method": "PUT", "body": {"status": 2}}])
    cd = _rule(r, "cd", [{"address": f"{st}/status", "operator": "ddx", "value": "PT00:00:05"},
                         {"address": f"{st}/status", "operator": "gt", "value": "0"}],
               [{"address": f"/sensors/{out}/state", "method": "PUT", "body": {"status": 9}}])
    b = Both(r)
    b.put(st, {"status": 1})
    b.check(mem, out)
    assert b.fired() == [lo]
    b.wait(3)
    b.put(st, {"status": 1})  # same value: lastupdated moves, the status countdown does not restart
    b.wait(2.5)
    b.check(mem, out)
    assert b.fired() == [lo, lo, cd]
    b.put(st, {"status": 3})
    b.wait(5.5)
    b.check(mem, out)
    assert b.fired()[-2:] == [hi, cd]
    _other_room_untouched(r)


def test_switch_lastupdated_ddx_long_press_shape_matches_oracle(house: Rig) -> None:
    """oracle. The household's 58 `ZLLSwitch lastupdated ddx`: a countdown re-armed by every press."""
    r = house
    sw = _sid(r.e, DIMMER, "switch")
    rid = _rule(r, "after", [{"address": f"/sensors/{sw}/state/lastupdated", "operator": "ddx", "value": "PT00:00:04"},
                             {"address": f"/sensors/{sw}/state/buttonevent", "operator": "eq", "value": "1002"}],
                [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True, "bri": 33}}])
    b = Both(r)
    b.press()
    b.wait(3)
    b.press()  # re-arms
    b.wait(3)
    b.check()
    assert b.fired() == []
    b.wait(1.5)
    b.check()
    assert b.fired() == [rid] and b.l8() == (True, 33)
    _other_room_untouched(r)


def test_clip_presence_eq_dx_and_write_match_oracle(house: Rig) -> None:
    """oracle. The household's 6 CLIPPresence rules: a rule writes `presence`, another reads it (`eq` + `dx`)."""
    r = house
    cp = _id(r.write("POST", "/sensors", {"name": "virt", "type": "CLIPPresence", "modelid": "m",
                                          "manufacturername": "m", "swversion": "1", "uniqueid": "virt",
                                          "state": {"presence": False}}))
    sw = _sid(r.e, DIMMER, "switch")
    p = f"/sensors/{cp}/state"
    w = _rule(r, "w", [{"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}],
              [{"address": p, "method": "PUT", "body": {"presence": True}}])
    rd = _rule(r, "rd", [{"address": f"{p}/presence", "operator": "eq", "value": "true"},
                         {"address": f"{p}/lastupdated", "operator": "dx"}],
               [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True, "bri": 77}}])
    b = Both(r)
    b.press()
    b.check()
    assert b.fired() == [w, rd] and b.l8() == (True, 77)
    _other_room_untouched(r)


def test_lightlevel_dark_eq_dx_matches_oracle(house: Rig) -> None:
    """oracle for the rule half; the lux -> `dark` mapping is the engine's (tholddark 16000, no bridge comparison).
    The household's 23 `dark dx` and 46 `dark eq` conditions: lights on when the room turns dark."""
    r = house
    ll = _sid(r.e, MOTION, "lightlevel")
    rid = _rule(r, "dusk", [{"address": f"/sensors/{ll}/state/dark", "operator": "eq", "value": "true"},
                            {"address": f"/sensors/{ll}/state/dark", "operator": "dx"}],
                [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True, "bri": 44}}])
    b = Both(r)

    def lux(v: float) -> None:
        r.zb.motion(MOTION, illuminance=v)
        r.settle()
        st = r.e.res["sensors"][ll]["state"]
        b.sim.ext_set(ll, {k: st[k] for k in ("lightlevel", "dark", "daylight")})

    lux(1000)
    b.check()
    assert b.fired() == [] and r.e.res["sensors"][ll]["state"]["dark"] is False
    lux(1)
    b.check()
    assert b.fired() == [rid] and b.l8() == (True, 44)
    lux(2)  # still dark: no edge
    b.check()
    assert b.fired() == [rid]
    _other_room_untouched(r)


@pytest.mark.parametrize("when", ["PT00:00:06", "PT00:00:06A00:00:05"], ids=["timer", "timer+A"])
def test_household_timer_schedule_forms_are_refused(house: Rig, when: str) -> None:
    """`POST /schedules` of either household timer form is refused (no client create); imported, both forms
    run (tests/engine/test_timer_schedules.py)."""
    mem = _mem(house, "m")
    out = house.write("POST", "/schedules", {"name": "t", "time": when, "status": "disabled", "autodelete": False,
                                             "command": {"address": f"/api/{house.web_user}/sensors/{mem}/state",
                                                         "method": "PUT", "body": {"status": 2}}})
    assert "error" in out[0], out


def test_scene_recall_with_transitiontime_matches_oracle(house: Rig) -> None:
    """oracle for the end state (model-only); the transition reaching the bulb is the engine's (4 household actions)."""
    r = house
    s = _scene(r, "s", {"8": {"on": True, "bri": 90}})
    sw = _sid(r.e, DIMMER, "switch")
    rid = _rule(r, "fade", [{"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}],
                [{"address": "/groups/82/action", "method": "PUT", "body": {"scene": s, "transitiontime": 7}}])
    b = Both(r)
    n0 = len(r.zb.frames)
    b.press()
    b.check()
    assert b.fired() == [rid] and b.l8() == (True, 90)
    sets = [p for d, t, p in r.zb.frames[n0:] if d == "in" and t.endswith("/set")]
    assert sets and all(p.get("transition") == 0.7 for p in sets), sets
    _other_room_untouched(r)
