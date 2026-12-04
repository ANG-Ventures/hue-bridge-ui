"""Owned accessory models over the engine's MQTT ingest: coverage + event parity.

Model / endpoint / gesture coverage is read off the four-bridge baseline (`tests/fixtures/house-a`), the
converter vocabulary off zigbee-herdsman-converters 26.125.0 as transcribed in `fake_z2m.CONVERTER_ACTIONS`. Each
drill drives the fake Z2M (which publishes like Z2M with `cache_state: true`) and reads the effect off the v1 sensor
and the `fires/` records. The accessory matrix (kept privately) says what is still a physical check.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.engine.devices import (
    ACTIONS,
    IGNORED_ACTIONS,
    MOTION_MODELS,
    NO_V1_MODELS,
    ROTARY_MODELS,
    SWITCH_MODELS,
    lightlevel_from,
    rotary_of,
)
from tests.engine.conftest import Rig, make_rig
from tests.engine.fake_z2m import CONVERTER_ACTIONS, DEFAULT_DEVICES, BENCH_PROFILE, Z2M_DEFAULT_PROFILE, \
    FakeBroker, device

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "house-a"
BRIDGES = sorted(p.name for p in FIX.iterdir() if (p / "v1_full.json").exists())
RWL, RDM1, RDM4, DIAL = "0x0017880100000a01", "0x0017880100000a02", "0x0017880100000a03", "0x0017880100000a04"
SML3, SML4, SOC = "0x0017880100000a05", "0x0017880100000a06", "0x0017880100000a07"
OWNED = [("dim", RWL, "RWL022"), ("wsm1", RDM1, "RDM001"), ("wsm4", RDM4, "RDM004"), ("dial", DIAL, "RDM002"),
         ("pir3", SML3, "SML003"), ("pir4", SML4, "SML004"), ("door", SOC, "SOC001")]
BUTTONS = {"RWL022": ["on", "up", "down", "off"], "RDM001": ["left", "right"], "RDM004": ["left", "right"],
           "RDM002": ["button_1", "button_2", "button_3", "button_4"]}
SWITCHES = [(RWL, "RWL022"), (RDM1, "RDM001"), (RDM4, "RDM004"), (DIAL, "RDM002")]


def _v1(bridge: str) -> dict[str, Any]:
    return dict(json.loads((FIX / bridge / "v1_full.json").read_text()))


def _v2_devices(bridge: str) -> list[dict[str, Any]]:
    d = json.loads((FIX / bridge / "v2_all.json").read_text())
    return [x for x in d["data"] if x.get("type") == "device"]


def _broker(profile: str = BENCH_PROFILE) -> FakeBroker:
    return FakeBroker(devices=json.loads(json.dumps(DEFAULT_DEVICES)) +
                      [device(n, i, m, "accessory") for n, i, m in OWNED], profile=profile)


@pytest.fixture(params=[BENCH_PROFILE, Z2M_DEFAULT_PROFILE])
def r(request: pytest.FixtureRequest, tmp_path: Path) -> Iterator[Rig]:
    rig = make_rig(tmp_path / "engine", zb=_broker(request.param))
    yield rig
    rig.e.store.close()


def _sid(r: Rig, ieee: str, kind: str) -> str:
    return str(r.e.store.meta["sensormap"][f"{ieee}/{kind}"])


def _rule(r: Rig, conds: list[dict[str, Any]], bri: int = 120) -> str:
    out = r.write("POST", "/rules", {"name": f"r{bri}", "conditions": conds, "actions": [
        {"address": "/groups/82/action", "method": "PUT", "body": {"on": True, "bri": bri}}]})
    return str(out[0]["success"]["id"])


def _dx(sid: str) -> dict[str, str]:
    return {"address": f"/sensors/{sid}/state/lastupdated", "operator": "dx"}


def _intents(r: Rig, rid: str) -> int:
    return sum(1 for x in r.e.fires.records if x["kind"] == "intent" and x.get("rule_id") == rid)


def _st(r: Rig, sid: str) -> dict[str, Any]:
    return dict(r.e.res["sensors"][sid]["state"])


# ------------------------------------------------------------------ coverage off the four-bridge fixtures
def test_every_owned_accessory_model_is_classified() -> None:
    """Every non-light device model on the four bridges is mapped (switch/motion) or known with no v1 sensor."""
    seen: set[str] = set()
    for b in BRIDGES:
        for d in _v2_devices(b):
            rtypes = {s["rtype"] for s in d.get("services", [])}
            if "light" in rtypes or "bridge" in rtypes:
                continue
            seen.add(d["product_data"]["model_id"])
    assert seen == {"RDM001", "RDM002", "RDM004", "RWL022", "SML003", "SML004", "SOC001"}, seen
    assert seen <= SWITCH_MODELS | MOTION_MODELS | NO_V1_MODELS
    v1_models = {s.get("modelid") for b in BRIDGES for s in _v1(b)["sensors"].values()}
    assert "SOC001" not in v1_models  # the bridges give it no v1 sensor either: ingest_ignored is parity


def test_fixture_buttonevents_and_rule_values_are_producible() -> None:
    """Every `buttonevent` a bridge declares in `capabilities.inputs` is in the model's table, except the v1
    `long_press` (x004 dimmer / x010 dial) Z2M cannot produce; every value an installed rule compares is producible."""
    declared: dict[str, set[int]] = {}
    used: dict[str, set[int]] = {}
    for b in BRIDGES:
        v1 = _v1(b)
        for s in v1["sensors"].values():
            if s.get("type") == "ZLLSwitch" and s.get("modelid") in SWITCH_MODELS:
                for inp in s.get("capabilities", {}).get("inputs") or []:
                    for ev in inp["events"]:
                        declared.setdefault(s["modelid"], set()).add(int(ev["buttonevent"]))
        for rule in v1.get("rules", {}).values():
            for c in rule["conditions"]:
                m = re.fullmatch(r"/sensors/(\d+)/state/buttonevent", c["address"])
                s = v1["sensors"].get(m.group(1)) if m else None
                if s and s.get("type") == "ZLLSwitch" and c["operator"] == "eq":
                    used.setdefault(s["modelid"], set()).add(int(c["value"]))
    assert set(declared) == {"RDM001", "RDM002", "RDM004", "RWL022"}
    for model, codes in declared.items():
        table = set(ACTIONS[model].values())
        missing = codes - table
        assert missing == {"RWL022": {1004, 2004, 3004, 4004}, "RDM002": {1010, 2010, 3010, 4010}}.get(model, set()), \
            (model, missing)
    for model, codes in used.items():
        assert codes <= set(ACTIONS[model].values()), (model, codes - set(ACTIONS[model].values()))


def test_converter_vocabulary_is_total() -> None:
    """Every `action` value the pinned converter can emit is mapped, deliberately ignored, or a dial rotation."""
    for model, values in CONVERTER_ACTIONS.items():
        for a in values:
            mapped = a in ACTIONS[model] or a in IGNORED_ACTIONS[model] or \
                (model in ROTARY_MODELS and rotary_of(a, {"action_time": 1}) is not None)
            assert mapped, (model, a)


def test_sensors_match_the_bridges_types_and_endpoints(r: Rig) -> None:
    """The v1 sensors per model (type + uniqueid endpoint/cluster suffix) are the ones the bridges carry, minus
    ZLLTemperature (not ingested; no installed rule names one)."""
    want: dict[str, set[tuple[str, str]]] = {}
    for b in BRIDGES:
        for s in _v1(b)["sensors"].values():
            if s.get("modelid") in SWITCH_MODELS | MOTION_MODELS and s.get("type") != "ZLLTemperature":
                want.setdefault(s["modelid"], set()).add((s["type"], s["uniqueid"][24:]))
    got: dict[str, set[tuple[str, str]]] = {}
    for s in r.e.res["sensors"].values():
        if s.get("modelid") in want:
            got.setdefault(s["modelid"], set()).add((s["type"], s["uniqueid"][24:]))
    assert {m: got.get(m) for m in want} == want
    assert not any(s.get("modelid") == "SOC001" for s in r.e.res["sensors"].values())


# ------------------------------------------------------------------ gestures: press, hold, repeat, release
@pytest.mark.parametrize("ieee,model", SWITCHES)
def test_gesture_sequence_per_button(r: Rig, ieee: str, model: str) -> None:
    sid = _sid(r, ieee, "switch")
    rid = _rule(r, [_dx(sid)])
    for n, b in enumerate(BUTTONS[model], start=1):
        seq = [(f"{b}_press", n * 1000), (f"{b}_press_release", n * 1000 + 2), (f"{b}_press", n * 1000),
               (f"{b}_hold", n * 1000 + 1), (f"{b}_hold", n * 1000 + 1), (f"{b}_hold", n * 1000 + 1),
               (f"{b}_hold_release", n * 1000 + 3)]
        for action, code in seq:
            before = _intents(r, rid)
            r.zb.report(ieee, action=action, battery=87, linkquality=60)
            r.settle(0.3)
            assert _st(r, sid)["buttonevent"] == code, (action, _st(r, sid))
            assert _intents(r, rid) == before + 1, action  # every hold repeat is its own event (Z2M repeats it)
    assert r.e.res["sensors"][sid]["config"]["battery"] == 87


@pytest.mark.parametrize("ieee,model", SWITCHES)
def test_device_mode_and_derived_actions_are_ignored_not_unknown(r: Rig, ieee: str, model: str) -> None:
    sid = _sid(r, ieee, "switch")
    rid = _rule(r, [_dx(sid)])
    for a in sorted(IGNORED_ACTIONS[model]):
        r.zb.report(ieee, action=a)
    r.zb.report(ieee, action="left_press" if model == "RWL022" else "on_press")  # another model's vocabulary
    r.settle(0.5)
    assert _intents(r, rid) == 0 and _st(r, sid)["buttonevent"] is None
    assert r.e.counters["ingest_ignored"] == len(IGNORED_ACTIONS[model])
    assert r.e.counters["ingest_unknown"] == 1  # LOUD: a value the model's table does not know


def test_missing_events_are_never_synthesised(r: Rig) -> None:
    """A lost release, a release with no press, a hold_release with no hold: each message is exactly one event
    carrying its own code; the engine never invents the missing half."""
    sid = _sid(r, RWL, "switch")
    rid = _rule(r, [{"address": f"/sensors/{sid}/state/buttonevent", "operator": "eq", "value": "1000"}, _dx(sid)])
    codes = []
    for a in ("on_press", "on_press", "on_press_release", "off_hold_release", "on_press"):
        r.zb.report(RWL, action=a)
        r.settle(0.2)
        codes.append(_st(r, sid)["buttonevent"])
    assert codes == [1000, 1000, 1002, 4003, 1000]
    assert _intents(r, rid) == 3  # every press fires, even the one whose release was lost
    r.zb.report(RWL, battery=50)  # a report with no action: config only, no evaluation
    r.settle(0.2)
    assert _intents(r, rid) == 3 and _st(r, sid)["buttonevent"] == 1000


# ------------------------------------------------------------------ the tap dial's rotary
def test_rotary_direction_range_and_start_repeat(r: Rig) -> None:
    rot = _sid(r, DIAL, "rotary")
    # the fixture's top bucket on Back (`expectedrotation gt 424` + lastupdated dx)
    rid = _rule(r, [{"address": f"/sensors/{rot}/state/expectedrotation", "operator": "gt", "value": "424"},
                    _dx(rot)])
    left = _rule(r, [{"address": f"/sensors/{rot}/state/expectedrotation", "operator": "lt", "value": "-1"},
                     _dx(rot)], bri=60)
    seen = []
    for action, typ, steps in (("dial_rotate_right_step", "step", 5), ("dial_rotate_right_slow", "rotate", 40),
                               ("dial_rotate_right_fast", "rotate", 106), ("dial_rotate_right_fast", "rotate", 107),
                               ("dial_rotate_left_fast", "step", 127)):
        r.zb.report(DIAL, action=action, action_type=typ, action_time=steps,
                    action_direction="left" if "left" in action else "right")
        r.settle(0.2)
        st = _st(r, rot)
        seen.append((st["rotaryevent"], st["expectedrotation"], st["expectedeventduration"]))
    assert seen == [(1, 20, 400), (2, 160, 400), (2, 424, 400), (2, 428, 400), (1, -508, 400)]
    assert _intents(r, rid) == 1 and _intents(r, left) == 1
    sw = _sid(r, DIAL, "switch")
    assert _st(r, sw)["buttonevent"] is None  # a rotation never touches the button sensor
    r.zb.report(DIAL, action="brightness_step_up", action_step_size=35)  # the converter's derived action
    r.settle(0.2)
    assert _st(r, rot)["expectedrotation"] == -508 and r.e.counters["ingest_ignored"] == 1


def test_rotary_without_action_type_uses_the_idle_rule() -> None:
    assert rotary_of("dial_rotate_left_slow", {"action_time": 30}) == (-120, None)
    assert rotary_of("dial_rotate_right_step", {}) is None
    assert rotary_of("button_1_press", {"action_time": 3}) is None


def test_rotary_start_after_idle_when_type_is_missing(r: Rig) -> None:
    rot = _sid(r, DIAL, "rotary")
    evs = []
    for gap in (0.0, 0.4, 0.4, 1.5, 0.3):
        r.settle(gap)
        r.zb._deliver(DIAL, {"action": "dial_rotate_right_step", "action_time": 2})  # no action_type at all
        r.e.pump()
        evs.append(_st(r, rot)["rotaryevent"])
    assert evs == [1, 2, 2, 1, 2]


# ------------------------------------------------------------------ motion + light level + temperature
def test_combined_motion_lux_temperature_report(r: Rig) -> None:
    pres, lvl = _sid(r, SML3, "presence"), _sid(r, SML3, "lightlevel")
    rp = _rule(r, [{"address": f"/sensors/{pres}/state/presence", "operator": "dx"}])
    rd = _rule(r, [{"address": f"/sensors/{lvl}/state/dark", "operator": "dx"}], bri=50)
    r.zb.report(SML3, occupancy=True, illuminance=45, illuminance_raw=16500, temperature=21.37, battery=90)
    r.settle(0.3)
    assert _st(r, pres)["presence"] is True
    assert (_st(r, lvl)["lightlevel"], _st(r, lvl)["dark"], _st(r, lvl)["daylight"]) == (16500, False, False)
    assert _intents(r, rp) == 1 and _intents(r, rd) == 1
    assert r.e.res["sensors"][pres]["config"]["battery"] == 90
    stamp = (_st(r, pres)["lastupdated"], _st(r, lvl)["lastupdated"])
    r.settle(2)
    r.zb.report(SML3, temperature=21.52)  # Z2M re-sends cached occupancy + illuminance with it
    r.settle(0.3)
    assert (_st(r, pres)["lastupdated"], _st(r, lvl)["lastupdated"]) == stamp  # no event
    assert _intents(r, rp) == 1 and _intents(r, rd) == 1
    assert not any("temperature" in s["state"] for s in r.e.res["sensors"].values())  # not ingested
    r.zb.report(SML3, occupancy=False, illuminance_raw=15000, illuminance=31)
    r.settle(0.3)
    assert _st(r, pres)["presence"] is False and _st(r, lvl)["dark"] is True
    assert _intents(r, rp) == 2 and _intents(r, rd) == 2
    assert r.e.counters["lightlevel_from_lux"] == 0


def test_battery_only_report_before_first_measurement_updates_both_sensors(r: Rig) -> None:
    """A fresh SML003 whose first report carries only `battery` sets the battery on BOTH v1
    sensors (presence + light level, one battery as on the bridge) and invents no motion/lux event or rule firing."""
    pres, lvl = _sid(r, SML3, "presence"), _sid(r, SML3, "lightlevel")
    rp = _rule(r, [{"address": f"/sensors/{pres}/state/presence", "operator": "dx"}])
    rl = _rule(r, [_dx(lvl)], bri=50)
    before = (_st(r, pres), _st(r, lvl))
    r.zb.report(SML3, battery=62)
    r.settle(0.3)
    assert r.e.res["sensors"][pres]["config"]["battery"] == 62
    assert r.e.res["sensors"][lvl]["config"]["battery"] == 62
    assert (_st(r, pres), _st(r, lvl)) == before  # no presence, no light level, no lastupdated
    assert _intents(r, rp) == 0 and _intents(r, rl) == 0


def test_combined_report_evaluates_presence_with_the_same_reports_dark(r: Rig) -> None:
    """Presence dx + dark eq true must see the light level from the SAME message."""
    pres, lvl = _sid(r, SML3, "presence"), _sid(r, SML3, "lightlevel")
    r.zb.report(SML3, occupancy=False, illuminance_raw=15000)
    r.settle(0.3)
    assert _st(r, lvl)["dark"] is True
    rp = _rule(r, [{"address": f"/sensors/{pres}/state/presence", "operator": "dx"},
                   {"address": f"/sensors/{pres}/state/presence", "operator": "eq", "value": "true"},
                   {"address": f"/sensors/{lvl}/state/dark", "operator": "eq", "value": "true"}])
    r.zb.report(SML3, occupancy=True, illuminance_raw=16500)  # one message: motion AND no longer dark
    r.settle(0.3)
    assert _st(r, pres)["presence"] is True and _st(r, lvl)["dark"] is False
    assert _intents(r, rp) == 0


def test_lux_fallback_is_counted_and_lossy() -> None:
    assert lightlevel_from({"illuminance_raw": 16000, "illuminance": 40}) == (16000, True)
    assert lightlevel_from({"illuminance": 40}) == (16022, False)  # 39.81 lx published as 40
    assert lightlevel_from({"illuminance": 0}) == (0, False)
    assert lightlevel_from({"illuminance_raw": True}) is None
    assert lightlevel_from({"temperature": 20}) is None


def test_lux_only_sensor_still_works_and_says_so(r: Rig) -> None:
    lvl = _sid(r, SML4, "lightlevel")
    r.zb.report(SML4, illuminance=40, occupancy=False)
    r.settle(0.3)
    assert _st(r, lvl)["lightlevel"] == 16022 and r.e.health()["lightlevel_from_lux"] == 1


# ------------------------------------------------------------------ reconnect, dedup, disabled
def test_reconnect_loses_edges_and_rebaselines_levels(r: Rig) -> None:
    rot, pres = _sid(r, DIAL, "rotary"), _sid(r, SML3, "presence")
    rd = _rule(r, [_dx(rot)])
    rp = _rule(r, [{"address": f"/sensors/{pres}/state/presence", "operator": "dx"}], bri=40)
    r.zb.report(SML3, occupancy=True, illuminance_raw=12000, temperature=20)
    r.settle(0.3)
    assert _intents(r, rp) == 1
    r.zb.drop_connection()
    r.settle()
    r.zb.report(DIAL, action="dial_rotate_right_slow", action_type="step", action_time=30)  # lost
    r.zb.reconnect()
    r.zb.report(SML3, temperature=20.5)  # the first message after reconnect: cached occupancy true = baseline
    r.settle(11)
    assert r.e.gate() is None
    assert _intents(r, rd) == 0 and _st(r, rot)["expectedrotation"] is None
    assert _intents(r, rp) == 1
    r.zb.report(DIAL, action="dial_rotate_right_slow", action_type="rotate", action_time=30)
    r.settle(0.3)
    assert _intents(r, rd) == 1 and _st(r, rot)["rotaryevent"] == 2  # the device said `rotate`


@pytest.mark.parametrize("before,after,fires", [((False, 15000), (True, 16500), 0),
                                                ((False, 16500), (True, 15000), 1)])
def test_combined_report_deferred_in_the_baseline_window_is_evaluated_once(
        tmp_path: Path, before: tuple[bool, int], after: tuple[bool, int], fires: int) -> None:
    """A combined report buffered while the window is open drains as one report: presence sees its own dark.
    Z2M default only: with no retained light state the window waits for /get replies (bench closes at once)."""
    r = make_rig(tmp_path / "engine", zb=_broker(Z2M_DEFAULT_PROFILE))
    pres, lvl = _sid(r, SML3, "presence"), _sid(r, SML3, "lightlevel")
    assert int(pres) < int(lvl)  # presence drains first: the order that exposed the mixed snapshot
    r.zb.report(SML3, occupancy=before[0], illuminance_raw=before[1])
    r.settle(0.3)
    rp = _rule(r, [{"address": f"/sensors/{pres}/state/presence", "operator": "dx"},
                   {"address": f"/sensors/{pres}/state/presence", "operator": "eq", "value": "true"},
                   {"address": f"/sensors/{lvl}/state/dark", "operator": "eq", "value": "true"}])
    r.zb.no_get = {d["ieee_address"] for d in r.zb.devices if r.zb._kind(d) == "light"}  # window stays open
    r.zb.drop_connection()
    r.settle()
    r.zb.reconnect()
    r.zb.report(SML3, occupancy=before[0], illuminance_raw=before[1])  # baseline: same as journaled
    r.settle(0.3)
    r.zb.report(SML3, occupancy=after[0], illuminance_raw=after[1])  # one message, buffered in the window
    r.settle(0.3)
    assert r.e.window_open and _intents(r, rp) == 0
    r.settle(11)
    assert r.e.gate() is None
    assert _st(r, pres)["presence"] is after[0] and _st(r, lvl)["lightlevel"] == after[1]
    assert _intents(r, rp) == fires
    r.e.store.close()


def test_dup_redelivery_of_a_dial_frame_is_dropped(r: Rig) -> None:
    rot = _sid(r, DIAL, "rotary")
    rid = _rule(r, [_dx(rot)])
    body = dict(action="dial_rotate_left_step", action_type="step", action_time=4)
    r.zb.report(DIAL, qos=1, **body)
    r.zb.report(DIAL, qos=1, dup=True, **body)  # the broker's QoS 1 redelivery within 2 s
    r.settle(0.3)
    assert _intents(r, rid) == 1 and r.e.counters["mqtt_dup_dropped"] == 1
    r.zb.report(DIAL, qos=1, **body)  # control: the same bytes with no DUP flag are a real second turn
    r.settle(0.3)
    assert _intents(r, rid) == 2


def test_retained_accessory_action_is_refused(r: Rig) -> None:
    sid = _sid(r, RDM4, "switch")
    rid = _rule(r, [_dx(sid)])
    r.zb.report(RDM4, action="left_press_release", retain=True)
    r.settle(0.3)
    assert _intents(r, rid) == 0 and r.e.counters["retained_action"] == 1


def test_contact_sensor_is_ignored_loudly_nowhere(r: Rig) -> None:
    r.zb.report(SOC, contact=False, tamper=False, battery=100)
    r.settle(0.3)
    assert r.e.counters["ingest_ignored"] == 1 and r.e.counters["ingest_unknown"] == 0


def test_disabled_engine_takes_no_edge_and_folds_levels(tmp_path: Path) -> None:
    rig = make_rig(tmp_path / "e", zb=_broker(), enabled=False)
    try:
        sw, rot = _sid(rig, RDM1, "switch"), _sid(rig, DIAL, "rotary")
        pres, lvl = _sid(rig, SML4, "presence"), _sid(rig, SML4, "lightlevel")
        rig.zb.report(RDM1, action="left_press")
        rig.zb.report(DIAL, action="dial_rotate_right_fast", action_type="step", action_time=90)
        rig.zb.report(SML4, occupancy=True, illuminance_raw=21000, temperature=5.1)
        rig.settle(0.5)
        assert _st(rig, sw)["buttonevent"] is None and _st(rig, rot)["expectedrotation"] is None
        assert _st(rig, pres)["presence"] is True and _st(rig, lvl)["lightlevel"] == 21000  # folded, tiles live
        assert not [x for x in rig.e.fires.records if x["kind"] == "intent"]
        assert rig.zb.frames and not [f for f in rig.zb.frames if f[0] == "in"]  # the engine published nothing
    finally:
        rig.e.store.close()
