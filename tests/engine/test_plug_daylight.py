"""Hue smart plug (LOM010, Z2M `switch` expose) as an on/off v1 light, and the Daylight sensor producer.

Offline: FakeBroker + VirtualClock. The plug exposes are the zigbee-herdsman-converters 26.125.0 definition
(the converter Zigbee2MQTT 2.14.3 pins); a catalogue fact, not a paired device. Locations are public cities.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from hue_bridge_ui.engine.clock import VirtualClock
from hue_bridge_ui.engine.core import Engine, EngineConfig, StartRefused
from hue_bridge_ui.engine.daylight import DaylightConfig, is_daylight, sun_times, window
from hue_bridge_ui.engine.devices import parse_devices, set_body
from hue_bridge_ui.engine.serve import daylight_from_env
from tests.engine.conftest import ENGINE_ID, _key
from tests.engine.fake_z2m import DEFAULT_DEVICES, FakeBroker, device
from tests._fixtures import HOUSE_TZ

PLUG = "0x00178801000a0010"
RELAY = "0x00124b00000a0011"
OTHER_PLUG = "0x00124b00000a0012"
GREENWICH = DaylightConfig(51.4769, 0.0, 30, -30)
SF = DaylightConfig(37.7749, -122.4194, 30, -30)


def _devices() -> list[dict[str, object]]:
    return [*json.loads(json.dumps(DEFAULT_DEVICES)),
            device("Garage Wall", PLUG, "LOM010", "plug"),
            device("Barn Relay", RELAY, "ZBMINIR2", "relay"),   # unrelated: same `switch` expose shape
            device("Kettle Plug", OTHER_PLUG, "TS011F", "relay")]  # unrelated third-party plug


# ------------------------------------------------------------------ device table
def test_lom010_switch_expose_is_onoff_light() -> None:
    d = parse_devices(_devices())
    assert d[PLUG].kind == "light" and d[PLUG].onoff_only and set(d[PLUG].features) == {"state"}


@pytest.mark.parametrize("ieee", [RELAY, OTHER_PLUG])
def test_unrelated_switch_exposes_stay_unsupported(ieee: str) -> None:
    assert parse_devices(_devices())[ieee].kind == "unsupported"


def test_lom010_without_a_settable_single_state_is_unsupported() -> None:
    bad = device("Garage Wall", PLUG, "LOM010", "plug")
    bad["definition"]["exposes"][0]["features"][0]["access"] = 5  # type: ignore[index]  # no SET bit
    assert parse_devices([bad])[PLUG].kind == "unsupported"
    multi = device("Garage Wall", PLUG, "LOM010", "plug")
    multi["definition"]["exposes"][0]["endpoint"] = "l1"  # type: ignore[index]
    assert parse_devices([multi])[PLUG].kind == "unsupported"


def test_plug_set_body_is_state_only() -> None:
    dev = parse_devices(_devices())[PLUG]
    assert set_body(dev, {"on": True, "bri": 127, "xy": [0.5, 0.4], "transitiontime": 4, "alert": "select"}, {}) == \
        {"state": "ON"}
    assert set_body(dev, {"bri": 127}, {}) == {}


# ------------------------------------------------------------------ engine with the plug
def _rig(tmp: Path | None, daylight: DaylightConfig | None = None, t0: datetime | None = None,
         clock: VirtualClock | None = None, zb: FakeBroker | None = None) -> tuple[Engine, FakeBroker, VirtualClock]:
    clock = clock or VirtualClock(t0 or datetime(2026, 10, 31, 12, 0, 0), tz=HOUSE_TZ)
    zb = zb or FakeBroker(devices=_devices())
    zb.now = clock.monotonic
    e = Engine(EngineConfig(ENGINE_ID, enabled=True, late_grace_s=30.0, daylight=daylight), state_dir=tmp,
               clock=clock, transport=zb)
    e.connect()
    _settle(e, zb, clock, 1.0)
    while e.gate() is not None and clock.now < 12:
        _settle(e, zb, clock, 0.5)
    return e, zb, clock


def _settle(e: Engine, zb: FakeBroker, clock: VirtualClock, s: float) -> None:
    e.pump()
    end = clock.now + s
    while clock.now < end - 1e-9:
        clock.now = min(end, clock.now + 0.1)
        zb.flush_deferred()
        e.pump()
        e.tick()


def _lid(e: Engine, ieee: str) -> str | None:
    return (e.store.meta.get("lightmap") or {}).get(ieee)


def test_engine_carries_plug_as_onoff_unit_and_not_the_relays() -> None:
    e, zb, clock = _rig(None)
    lid = _lid(e, PLUG)
    assert lid is not None and _lid(e, RELAY) is None and _lid(e, OTHER_PLUG) is None
    light = e.res["lights"][lid]
    assert light["type"] == "On/Off plug-in unit" and "bri" not in light["state"]
    assert lid in e.res["groups"]["0"]["lights"]


def test_scene_like_write_reaches_plug_as_state_only_and_echo_settles() -> None:
    e, zb, clock = _rig(None)
    lid = _lid(e, PLUG)
    assert lid is not None
    from hue_bridge_ui.engine.api import handle
    _, user = _key(e, "hue_bridge_ui#web")
    handle(e, "PUT", f"/api/{user}/lights/{lid}/state", {"on": True, "bri": 127, "xy": [0.5, 0.4], "transitiontime": 4})
    _settle(e, zb, clock, 1.0)
    sets = [b for d, t, b in zb.frames if d == "in" and t.endswith(f"{PLUG}/set")]
    assert sets == [{"state": "ON"}] and zb.unconverted == []
    st = e.res["lights"][lid]["state"]
    assert st["on"] is True and "bri" not in st and "xy" not in st
    assert not e.expect.get(lid) and e.counters["mirror_divergence"] == 0
    handle(e, "PUT", f"/api/{user}/lights/{lid}/state", {"bri": 50})  # dim on a plug: nothing published
    _settle(e, zb, clock, 0.5)
    assert [b for d, t, b in zb.frames if d == "in" and t.endswith(f"{PLUG}/set")] == [{"state": "ON"}]


def test_plug_switched_outside_is_an_event_relays_are_never_published() -> None:
    e, zb, clock = _rig(None)
    lid = _lid(e, PLUG)
    zb.state[PLUG]["state"] = "ON"
    zb._deliver(PLUG, dict(zb.state[PLUG]))
    zb._deliver(RELAY, {"state": "ON", "linkquality": 90})
    _settle(e, zb, clock, 0.5)
    assert e.res["lights"][lid]["state"]["on"] is True
    assert not [t for d, t, _ in zb.frames if d == "in" and (RELAY in t or OTHER_PLUG in t)]
    assert e.counters["ingest_unknown"] >= 1  # the relay message is counted, not acted on


# ------------------------------------------------------------------ sun maths
def test_sun_times_greenwich_solstice_within_three_minutes() -> None:
    rise, sset = sun_times(date(2026, 6, 21), GREENWICH.lat or 0, GREENWICH.lon or 0)
    assert rise is not None and sset is not None
    # published (HMNAO) Greenwich 21 Jun: sunrise 03:43, sunset 20:21 UTC
    assert abs((rise - datetime(2026, 6, 21, 3, 43, tzinfo=UTC)).total_seconds()) < 180
    assert abs((sset - datetime(2026, 6, 21, 20, 21, tzinfo=UTC)).total_seconds()) < 180


def test_offsets_shift_the_window_and_western_longitude_evening_is_daylight() -> None:
    rise, sset = sun_times(date(2026, 11, 23), SF.lat or 0, SF.lon or 0)
    assert rise is not None and sset is not None
    # SF 23 Nov: sunrise ~15:00 UTC (07:00 PST), sunset ~00:53 UTC next day (16:53 PST)
    noon_pst = datetime(2026, 11, 23, 20, 0, tzinfo=UTC)
    assert is_daylight(noon_pst, SF)[0] is True
    edge = is_daylight(noon_pst, SF)[1]
    assert edge is not None and 25 * 60 < (edge - rise).total_seconds() <= 35 * 60  # sunrise + 30 min
    assert is_daylight(datetime(2026, 11, 24, 0, 40, tzinfo=UTC), SF)[0] is False  # 16:40 PST: past sunset-30
    assert is_daylight(datetime(2026, 11, 23, 15, 15, tzinfo=UTC), SF)[0] is False  # 07:15 PST: before rise+30
    assert is_daylight(noon_pst, DaylightConfig())[0] is None


def test_polar_night_and_day() -> None:
    tromso = DaylightConfig(69.65, 18.96, 0, 0)
    assert is_daylight(datetime(2026, 12, 21, 11, 0, tzinfo=UTC), tromso)[0] is False
    assert is_daylight(datetime(2026, 6, 21, 23, 0, tzinfo=UTC), tromso)[0] is True


# ------------------------------------------------------------------ the engine's Daylight sensor
_DX_RULE = {"name": "dl.dx", "conditions": [{"address": "/sensors/1/state/daylight", "operator": "dx"}],
            "actions": [{"address": "/sensors/{m}/state", "method": "PUT", "body": {"status": 1}}]}


def _memory_and_rule(e: Engine, conds: list[dict[str, str]] | None = None) -> str:
    from hue_bridge_ui.engine.api import handle
    _, user = _key(e, "hue_bridge_ui#web")
    _, out, _ = handle(e, "POST", f"/api/{user}/sensors", {"name": "m", "type": "CLIPGenericStatus", "modelid": "m",
                                                          "manufacturername": "m", "swversion": "1", "uniqueid": "m",
                                                          "state": {"status": 0}})
    mid = out[0]["success"]["id"]
    rule = json.loads(json.dumps(_DX_RULE).replace("{m}", mid))
    if conds is not None:
        rule["conditions"] = conds
    _, out, _ = handle(e, "POST", f"/api/{user}/rules", rule)
    assert "success" in out[0], out
    return mid


def test_daylight_sensor_resource_hides_location() -> None:
    e, *_ = _rig(None, SF)
    s = e.res["sensors"]["1"]
    assert s["type"] == "Daylight" and s["config"]["configured"] is True
    assert s["config"]["lat"] == "none" and s["config"]["long"] == "none"
    assert s["config"]["sunriseoffset"] == 30 and s["config"]["sunsetoffset"] == -30
    assert "37.77" not in json.dumps(e.res) and "122.4" not in json.dumps(e.res)


def test_unconfigured_daylight_is_null_and_never_fires() -> None:
    e, zb, clock = _rig(None, DaylightConfig())
    mid = _memory_and_rule(e, [{"address": "/sensors/1/state/daylight", "operator": "eq", "value": "false"}])
    _settle(e, zb, clock, 5)
    assert e.res["sensors"]["1"]["state"]["daylight"] is None
    assert e.res["sensors"][mid]["state"]["status"] == 0


def test_startup_value_is_folded_without_an_edge() -> None:
    # 16:50 PST on 23 Nov: after sunset-30 -> false at start; the dx rule must not fire
    e, zb, clock = _rig(None, SF, datetime(2026, 11, 23, 16, 50, 0))
    mid = _memory_and_rule(e)
    _settle(e, zb, clock, 2)
    assert e.res["sensors"]["1"]["state"]["daylight"] is False
    assert e.res["sensors"][mid]["state"]["status"] == 0
    assert any(f.get("kind") == "daylight_init" for f in e.fires.since(0))


def test_live_transition_fires_dx_at_the_offset_boundary() -> None:
    # the evening boundary (sunset - 30 min) of 23 Nov PST, found by the producer itself, then start 20 s before it
    at = datetime(2026, 11, 24, 0, 0, tzinfo=UTC)  # 16:00 PST, daylight
    while is_daylight(at + timedelta(seconds=1), SF)[0]:
        at += timedelta(seconds=1)
    t0 = (at - timedelta(seconds=19)).replace(tzinfo=None) - timedelta(hours=8)  # naive PST
    e, zb, clock = _rig(None, SF, t0)
    mid = _memory_and_rule(e)
    assert e.res["sensors"]["1"]["state"]["daylight"] is True
    _settle(e, zb, clock, 15)
    assert e.res["sensors"][mid]["state"]["status"] == 0  # not yet
    _settle(e, zb, clock, 10)
    assert e.res["sensors"]["1"]["state"]["daylight"] is False
    assert e.res["sensors"][mid]["state"]["status"] == 1  # dx fired once, inside the grace
    assert e.res["sensors"]["1"]["state"]["lastupdated"] != "none"


def test_transition_missed_while_down_is_stale_not_an_edge(tmp_path: Path) -> None:
    clock = VirtualClock(datetime(2026, 11, 23, 16, 0, 0), tz=HOUSE_TZ)  # daylight true
    e, zb, _ = _rig(tmp_path / "eng", SF, clock=clock)
    mid = _memory_and_rule(e)
    assert e.res["sensors"]["1"]["state"]["daylight"] is True
    e.store.close()
    clock.now += 3600  # down across the 16:23 boundary
    zb2 = FakeBroker(devices=_devices(), state=json.loads(json.dumps(zb.state)))
    e2, zb2, _ = _rig(tmp_path / "eng", SF, clock=clock, zb=zb2)
    assert e2.res["sensors"]["1"]["state"]["daylight"] is False
    assert e2.res["sensors"][mid]["state"]["status"] == 0
    e2.store.close()


def test_clock_step_over_boundary_is_stale() -> None:
    e, zb, clock = _rig(None, SF, datetime(2026, 11, 23, 16, 0, 0))
    mid = _memory_and_rule(e)
    clock.now += 3600  # one tick sees an hour pass
    _settle(e, zb, clock, 0.2)
    assert e.res["sensors"]["1"]["state"]["daylight"] is False
    assert e.res["sensors"][mid]["state"]["status"] == 0
    assert any(f.get("kind") == "daylight_stale" for f in e.fires.since(0))


def test_daylight_env_parse_and_refusals() -> None:
    assert daylight_from_env({}) is None
    c = daylight_from_env({"HUE_BRIDGE_UI_ENGINE_DAYLIGHT": "37.77,-122.42"})
    assert c is not None and (c.sunriseoffset, c.sunsetoffset, c.sensor_id) == (30, -30, "1")
    c = daylight_from_env({"HUE_BRIDGE_UI_ENGINE_DAYLIGHT": "37.77,-122.42,15,-45,7"})
    assert c is not None and (c.sunriseoffset, c.sunsetoffset, c.sensor_id) == (15, -45, "7")
    for bad in ("x,y", "37.7", "95,0", "0,0,500,0", "0,0,30,-30,abc", "0,0,30,-30,0", "0,0,30,-30,-1",
                "0,0,30,-30,7,9", "nan,0"):
        with pytest.raises(StartRefused):
            daylight_from_env({"HUE_BRIDGE_UI_ENGINE_DAYLIGHT": bad})


# ------------------------------------------------------------------ daylight edges
@pytest.mark.parametrize(("at", "cfg"), [
    (datetime(2026, 4, 30, 17, 30, tzinfo=UTC), DaylightConfig(65, 150, 0, 0)),       # sunrise ~17:28 UTC Apr 30
    (datetime(2026, 5, 17, 6, 0, tzinfo=UTC), DaylightConfig(28.6139, 77.2090)),      # New Delhi 11:30 IST
    (datetime(2026, 11, 24, 3, 0, tzinfo=UTC), DaylightConfig(35.68, 139.69, 0, 0)),  # Tokyo 12:00 JST
])
def test_sunrise_on_the_previous_utc_date_keeps_its_date(at: datetime, cfg: DaylightConfig) -> None:
    assert is_daylight(at, cfg)[0] is True


@pytest.mark.parametrize("lon", [-150.0, -122.42, 0.0, 77.209, 139.69, 150.0, 179.0])
def test_successive_sunrises_are_a_day_apart_all_year(lon: float) -> None:
    cfg = DaylightConfig(35.0, lon, 30, -30)
    starts: set[datetime] = set()
    at = datetime(2026, 1, 1, tzinfo=UTC)
    while at.year == 2026:
        starts.update(a.replace(microsecond=0, second=0) for a, _ in window(at, cfg))
        at += timedelta(days=1)
    st = sorted(starts)
    gaps = [(b - a).total_seconds() / 3600 for a, b in zip(st, st[1:], strict=False)]
    assert max(abs(g - 24) for g in gaps) < 0.1  # never a skipped (48 h) or doubled day


def test_unset_daylight_retires_the_producers_sensor_only(tmp_path: Path) -> None:
    clock = VirtualClock(datetime(2026, 11, 23, 12, 0, 0), tz=HOUSE_TZ)
    e, zb, _ = _rig(tmp_path / "eng", SF, clock=clock)
    mid = _memory_and_rule(e)
    assert e.res["sensors"]["1"]["state"]["daylight"] is True
    e.store.close()
    zb2 = FakeBroker(devices=_devices(), state=json.loads(json.dumps(zb.state)))
    e2, zb2, _ = _rig(tmp_path / "eng", None, clock=clock, zb=zb2)  # HUE_BRIDGE_UI_ENGINE_DAYLIGHT removed
    s = e2.res["sensors"]["1"]
    assert s["type"] == "Daylight" and s["config"]["configured"] is False
    assert s["state"] == {"daylight": None, "lastupdated": "none"}
    assert e2.res["sensors"][mid]["type"] == "CLIPGenericStatus"  # an unrelated sensor is untouched
    e2.store.close()
    e3, *_ = _rig(tmp_path / "eng", SF, clock=clock, zb=FakeBroker(devices=_devices()))  # re-enabled: adopted again
    assert e3.res["sensors"]["1"]["config"]["configured"] is True
    assert e3.res["sensors"]["1"]["state"]["daylight"] is True
    e3.store.close()


def test_imported_daylight_sensor_is_not_retired_when_the_producer_never_ran(tmp_path: Path) -> None:
    e, *_ = _rig(tmp_path / "eng", None)
    with e.store.txn() as t:  # a Daylight sensor carried over by the importer, never written by the producer
        t.write("sensors", "1", {**json.loads(json.dumps(_IMPORTED_DL))})
    e.store.close()
    e2, *_ = _rig(tmp_path / "eng", None)
    assert e2.res["sensors"]["1"]["config"]["configured"] is True
    e2.store.close()


_IMPORTED_DL = {"name": "Daylight", "type": "Daylight", "modelid": "PHDL00", "manufacturername": "Signify",
                "swversion": "1.0", "state": {"daylight": True, "lastupdated": "2026-11-23T07:30:00"},
                "config": {"on": True, "configured": True, "sunriseoffset": 30, "sunsetoffset": -30}}


def test_small_clock_step_across_the_boundary_is_stale_not_an_edge() -> None:
    at = datetime(2026, 11, 24, 0, 0, tzinfo=UTC)
    while is_daylight(at + timedelta(seconds=1), SF)[0]:
        at += timedelta(seconds=1)
    t0 = (at - timedelta(seconds=20)).replace(tzinfo=None) - timedelta(hours=8)
    e, zb, clock = _rig(None, SF, t0)
    mid = _memory_and_rule(e)
    _settle(e, zb, clock, 13)  # ~5 s before the boundary
    assert e.res["sensors"]["1"]["state"]["daylight"] is True
    clock.wall0 += 10  # the wall clock steps 10 s while monotonic moves one tick: inside the 30 s grace
    _settle(e, zb, clock, 0.1)
    assert any(f.get("kind") == "clock_step" for f in e.fires.since(0))
    assert e.res["sensors"]["1"]["state"]["daylight"] is False
    assert e.res["sensors"][mid]["state"]["status"] == 0
    assert any(f.get("kind") == "daylight_stale" for f in e.fires.since(0))


def test_occupied_daylight_id_is_logged_and_left_alone(tmp_path: Path, caplog: pytest.LogCaptureFixture) -> None:
    e, *_ = _rig(tmp_path / "eng", None)
    mid = _memory_and_rule(e)  # a CLIP sensor holds the id the Daylight config names
    e.store.close()
    with caplog.at_level("WARNING", logger="hue_bridge_ui.engine"):
        e2, *_ = _rig(tmp_path / "eng", DaylightConfig(51.4769, 0.0, sensor_id=mid), zb=FakeBroker(devices=_devices()))
    assert e2.res["sensors"][mid]["type"] == "CLIPGenericStatus"
    assert any(f"Daylight producer off: sensor {mid} " in r.getMessage() for r in caplog.records)
    assert "51.47" not in caplog.text  # the location is never logged
    e2.store.close()


def test_plug_direct_write_drops_unsupported_fields_before_the_colour_checks() -> None:
    e, zb, clock = _rig(None)
    lid = _lid(e, PLUG)
    from hue_bridge_ui.engine.api import handle
    _, user = _key(e, "hue_bridge_ui#web")
    _, out, _ = handle(e, "PUT", f"/api/{user}/lights/{lid}/state", {"on": True, "hue": 10000})
    assert out == [{"success": {f"/lights/{lid}/state/on": True}},  # `hue` dropped before the colour checks
                   {"error": {"type": 6, "address": f"/lights/{lid}/state/hue",
                              "description": "parameter, hue, not available"}}], out
    _settle(e, zb, clock, 1.0)
    assert [b for d, t, b in zb.frames if d == "in" and t.endswith(f"{PLUG}/set")] == [{"state": "ON"}]
    _, out, _ = handle(e, "PUT", f"/api/{user}/lights/{lid}/state", {"bri": 50})  # nothing a plug takes
    assert out == [{"error": {"type": 6, "address": f"/lights/{lid}/state/bri",
                              "description": "parameter, bri, not available"}}], out
    _settle(e, zb, clock, 0.5)
    assert [b for d, t, b in zb.frames if d == "in" and t.endswith(f"{PLUG}/set")] == [{"state": "ON"}]


def test_sunset_before_mean_noon_at_polar_night_onset_stays_on_its_day() -> None:
    rise, sset = sun_times(date(2026, 11, 1), 76.32, 0.0)
    assert rise is not None and sset is not None and rise < sset
    assert abs((sset - datetime(2026, 11, 1, 11, 56, tzinfo=UTC)).total_seconds()) < 600
    assert is_daylight(datetime(2026, 11, 1, 13, 0, tzinfo=UTC), DaylightConfig(76.32, 0.0, 0, 0))[0] is False


def _sunset_rig(tmp: Path, ddx: bool) -> tuple[Engine, FakeBroker, VirtualClock, str]:
    at = datetime(2026, 11, 24, 0, 0, tzinfo=UTC)
    while is_daylight(at + timedelta(seconds=1), SF)[0]:
        at += timedelta(seconds=1)
    clock = VirtualClock((at - timedelta(seconds=5)).replace(tzinfo=None) - timedelta(hours=8), tz=HOUSE_TZ)
    e, zb, _ = _rig(tmp, SF, clock=clock)
    conds = [{"address": "/sensors/1/state/daylight", "operator": "ddx", "value": "PT01:00:00"}] if ddx else None
    mid = _memory_and_rule(e, conds)
    _settle(e, zb, clock, 10)  # the live sunset edge arms the ddx
    assert e.res["sensors"]["1"]["state"]["daylight"] is False
    return e, zb, clock, mid


def test_daylight_ddx_fires_an_hour_after_a_live_sunset(tmp_path: Path) -> None:  # the control for the next test
    e, zb, clock, mid = _sunset_rig(tmp_path / "eng", ddx=True)
    _settle(e, zb, clock, 3600)
    assert e.res["sensors"][mid]["state"]["status"] == 1
    e.store.close()


def test_retiring_daylight_disarms_its_pending_ddx(tmp_path: Path) -> None:
    e, zb, clock, mid = _sunset_rig(tmp_path / "eng", ddx=True)
    _settle(e, zb, clock, 600)
    e.store.close()
    zb2 = FakeBroker(devices=_devices(), state=json.loads(json.dumps(zb.state)))
    e2, zb2, _ = _rig(tmp_path / "eng", None, clock=clock, zb=zb2)  # restarted with HUE_BRIDGE_UI_ENGINE_DAYLIGHT unset
    assert e2.res["sensors"]["1"]["state"]["daylight"] is None
    assert not [k for k in e2.store.meta.get("changed_at") or {} if k.startswith("sensors/1/")]
    _settle(e2, zb2, clock, 3600)
    assert e2.res["sensors"][mid]["state"]["status"] == 0
    e2.store.close()


# ------------------------------------------------------------------ daylight producer restarts
def _plug_sets(zb: FakeBroker) -> list[object]:
    return [b for d, t, b in zb.frames if d == "in" and t.endswith(f"{PLUG}/set")]


def test_mixed_plug_write_acknowledges_only_the_fields_it_applied() -> None:
    e, zb, clock = _rig(None)
    lid = _lid(e, PLUG)
    assert lid is not None
    from hue_bridge_ui.engine.api import handle
    _, user = _key(e, "hue_bridge_ui#web")
    _, out, _ = handle(e, "PUT", f"/api/{user}/lights/{lid}/state", {"on": True, "bri": 127, "hue": 10000})
    p = f"/lights/{lid}/state"
    assert out == [{"success": {f"{p}/on": True}},
                   {"error": {"type": 6, "address": f"{p}/bri", "description": "parameter, bri, not available"}},
                   {"error": {"type": 6, "address": f"{p}/hue", "description": "parameter, hue, not available"}}], out
    _settle(e, zb, clock, 1.0)
    assert _plug_sets(zb) == [{"state": "ON"}]  # the applied field was really published, and echoed
    assert e.res["lights"][lid]["state"]["on"] is True and not e.expect.get(lid)
    _, out, _ = handle(e, "PUT", f"/api/{user}/lights/{lid}/state", {"on": False})  # all supported: all success
    assert out == [{"success": {f"{p}/on": False}}], out
    _settle(e, zb, clock, 1.0)
    assert _plug_sets(zb) == [{"state": "ON"}, {"state": "OFF"}]


def test_mixed_write_to_a_bulb_still_acknowledges_every_field() -> None:
    e, zb, clock = _rig(None)
    lid = _lid(e, "0x0017880100000008")
    from hue_bridge_ui.engine.api import handle
    _, user = _key(e, "hue_bridge_ui#web")
    _, out, _ = handle(e, "PUT", f"/api/{user}/lights/{lid}/state", {"on": True, "bri": 127})
    assert out == [{"success": {f"/lights/{lid}/state/on": True}}, {"success": {f"/lights/{lid}/state/bri": 127}}]


def _clip(e: Engine, name: str) -> str:
    from hue_bridge_ui.engine.api import handle
    _, user = _key(e, "hue_bridge_ui#web")
    _, out, _ = handle(e, "POST", f"/api/{user}/sensors", {"name": name, "type": "CLIPGenericStatus", "modelid": name,
                                                          "manufacturername": "m", "swversion": "1", "uniqueid": name,
                                                          "state": {"status": 0}})
    return str(out[0]["success"]["id"])


def _ddx_rule(e: Engine, watch: str, target: str, delay: str) -> None:
    from hue_bridge_ui.engine.api import handle
    _, user = _key(e, "hue_bridge_ui#web")
    _, out, _ = handle(e, "POST", f"/api/{user}/rules", {
        "name": f"ddx.{target}", "conditions": [{"address": watch, "operator": "ddx", "value": delay}],
        "actions": [{"address": f"/sensors/{target}/state", "method": "PUT", "body": {"status": 1}}]})
    assert "success" in out[0], out


def _evening_rig(tmp: Path, delay: str) -> tuple[Engine, FakeBroker, VirtualClock, str, str, str]:
    """Live sunset arms a Daylight ddx; an unrelated CLIP ddx is armed 60 s later with the same delay."""
    at = datetime(2026, 11, 24, 0, 0, tzinfo=UTC)
    while is_daylight(at + timedelta(seconds=1), SF)[0]:
        at += timedelta(seconds=1)
    clock = VirtualClock((at - timedelta(seconds=5)).replace(tzinfo=None) - timedelta(hours=8), tz=HOUSE_TZ)
    e, zb, _ = _rig(tmp, SF, clock=clock)
    dl_out, src, other_out = _clip(e, "dl_out"), _clip(e, "src"), _clip(e, "other_out")
    _ddx_rule(e, "/sensors/1/state/daylight", dl_out, delay)
    _ddx_rule(e, f"/sensors/{src}/state/status", other_out, delay)
    _settle(e, zb, clock, 10)  # the live sunset edge arms the Daylight ddx
    assert e.res["sensors"]["1"]["state"]["daylight"] is False
    _settle(e, zb, clock, 50)
    from hue_bridge_ui.engine.api import handle
    _, user = _key(e, "hue_bridge_ui#web")
    handle(e, "PUT", f"/api/{user}/sensors/{src}/state", {"status": 5})
    _settle(e, zb, clock, 1)
    return e, zb, clock, dl_out, src, other_out


def _restart(tmp: Path, e: Engine, zb: FakeBroker, clock: VirtualClock, down_s: float) -> tuple[Engine, FakeBroker]:
    e.store.close()
    clock.now += down_s
    zb2 = FakeBroker(devices=_devices(), state=json.loads(json.dumps(zb.state)))
    e2, zb2, _ = _rig(tmp, SF, clock=clock, zb=zb2)
    return e2, zb2


def test_daylight_folded_on_restart_drops_the_old_transitions_ddx_only(tmp_path: Path) -> None:
    # sunset ~16:23 PST arms PT16:00:00 (due ~08:23 next day); down 15.5 h across the morning boundary (~07:31)
    e, zb, clock, dl_out, _, other_out = _evening_rig(tmp_path / "eng", "PT16:00:00")
    e2, zb2 = _restart(tmp_path / "eng", e, zb, clock, 15.5 * 3600)
    assert e2.res["sensors"]["1"]["state"]["daylight"] is True  # folded to morning
    _settle(e2, zb2, clock, 1800)  # past both due times, inside the grace window of each
    assert e2.res["sensors"][dl_out]["state"]["status"] == 0  # the sunset trigger no longer describes the value
    assert e2.res["sensors"][other_out]["state"]["status"] == 1  # the unrelated ddx still fires on time
    assert not [f for f in e2.fires.since(0) if f.get("kind") == "timer_dropped"]
    assert not [k for k in e2.store.meta.get("changed_at") or {} if k.startswith("sensors/1/state/")]
    e2.store.close()


def test_daylight_unchanged_across_restart_keeps_its_ddx(tmp_path: Path) -> None:
    # same rig, down 10 min after sunset: still dark at restart, so the sunset ddx (PT01:00:00) is still valid
    e, zb, clock, dl_out, _, other_out = _evening_rig(tmp_path / "eng", "PT01:00:00")
    e2, zb2 = _restart(tmp_path / "eng", e, zb, clock, 600)
    assert e2.res["sensors"]["1"]["state"]["daylight"] is False
    _settle(e2, zb2, clock, 2400)  # ~45 min after sunset: not yet
    assert e2.res["sensors"][dl_out]["state"]["status"] == 0
    _settle(e2, zb2, clock, 1200)
    assert e2.res["sensors"][dl_out]["state"]["status"] == 1
    assert e2.res["sensors"][other_out]["state"]["status"] == 1
    e2.store.close()
