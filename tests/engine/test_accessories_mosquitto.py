"""Owned accessory payloads over a REAL mosquitto and the production `PahoTransport`.

`test_accessories.py` drives the in-process `FakeBroker` for the edge cases; this module proves the same ingest
path end to end over the wire: a `z2m`-user paho client publishes representative RWL022 button, RDM002 rotary and
SML003 combined motion/lux/temperature payloads (Z2M `cache_state: true` shape), the engine receives them through
`PahoTransport` (MQTT 3.1.1, clean session, QoS 1 subscribe), and the v1 sensors and `fires/` records are read
back. Reconnect is a real broker-side drop: a session takeover under the engine's client id, after which paho
reconnects on its own and the engine re-opens its gate.

Same broker fixture and skip/require rule as `test_mosquitto_floor.py` (`HUE_BRIDGE_UI_REQUIRE_MOSQUITTO=1` fails
instead of skipping). No Z2M, no Zigbee, no paired device: the payloads are hand-built in the converter's shape.
"""

from __future__ import annotations

import threading
import time
import uuid
from collections.abc import Iterator
from typing import Any

import pytest

from hue_bridge_ui.engine.mqtt import DEFAULT_BASE
from tests.engine.test_mosquitto_floor import PW, Broker, Client, _pump_until, broker  # noqa: F401

import paho.mqtt.client as paho  # noqa: E402  (the floor module above already skipped/failed without paho)
from paho.mqtt.enums import CallbackAPIVersion  # noqa: E402

LIGHT = "0x0017880100000008"
RWL, DIAL, SML3 = "0x0017880100000b01", "0x0017880100000b04", "0x0017880100000b05"


def _seed(z: Client) -> None:
    from tests.engine.fake_z2m import device
    devices = [device("l8", LIGHT, "LCA003", "light"), device("dim", RWL, "RWL022", "accessory"),
               device("dial", DIAL, "RDM002", "accessory"), device("pir3", SML3, "SML003", "accessory")]
    z.pub(f"{DEFAULT_BASE}/bridge/devices", devices, retain=True)
    z.pub(f"{DEFAULT_BASE}/bridge/groups", [], retain=True)
    z.pub(f"{DEFAULT_BASE}/bridge/info", {"config": {"advanced": {"output": "json", "legacy_api": False}}},
          retain=True)
    z.pub(f"{DEFAULT_BASE}/bridge/state", {"state": "online"}, retain=True)
    z.pub(f"{DEFAULT_BASE}/{LIGHT}", {"state": "OFF", "brightness": 10, "color_temp": 366}, retain=True)


@pytest.fixture
def rig(broker: Broker) -> Iterator[tuple[Any, Any, Client]]:  # noqa: F811
    from hue_bridge_ui.engine.clock import SystemClock
    from hue_bridge_ui.engine.core import Engine, EngineConfig, Principal
    from hue_bridge_ui.engine.mqtt import PahoTransport

    z = Client(broker, "z2m")
    _seed(z)
    t = PahoTransport(broker.host, broker.port, username="engine", password=PW["engine"], base=DEFAULT_BASE,
                      client_id=f"hue-bridge-ui-engine-{uuid.uuid4().hex[:6]}")
    e = Engine(EngineConfig("02A1B2C3D4E5F601", enabled=True, light_ids={LIGHT: "8"}, group_ids={}),
               state_dir=None, clock=SystemClock(), transport=t)
    e.connect()
    kid, _ = e.keys.mint("hue_bridge_ui#web")
    e.test_web = Principal(kid, "hue_bridge_ui#web")  # type: ignore[attr-defined]
    try:
        assert _pump_until(e, lambda: e.gate() is None, 20), e.gate()
        yield e, t, z
    finally:
        t.close()
        z.close()


def _sid(e: Any, ieee: str, kind: str) -> str:
    return str(e.store.meta["sensormap"][f"{ieee}/{kind}"])


def _st(e: Any, sid: str) -> dict[str, Any]:
    return dict(e.res["sensors"][sid]["state"])


def _rule(e: Any, conds: list[dict[str, Any]]) -> str:
    name = f"r{uuid.uuid4().hex[:6]}"
    e.crud(e.test_web, "POST", "/rules", {"name": name, "conditions": conds, "actions": [
        {"address": "/lights/8/state", "method": "PUT", "body": {"on": True}}]})
    return next(str(k) for k, v in e.res["rules"].items() if v["name"] == name)


def _dx(sid: str) -> dict[str, str]:
    return {"address": f"/sensors/{sid}/state/lastupdated", "operator": "dx"}


def _intents(e: Any, rid: str) -> int:
    return sum(1 for x in e.fires.records if x["kind"] == "intent" and x.get("rule_id") == rid)


def test_button_rotary_and_motion_payloads_over_paho(rig: tuple[Any, Any, Client]) -> None:
    e, _, z = rig
    sw, rot = _sid(e, RWL, "switch"), _sid(e, DIAL, "rotary")
    pres, lvl = _sid(e, SML3, "presence"), _sid(e, SML3, "lightlevel")
    r_sw, r_rot = _rule(e, [_dx(sw)]), _rule(e, [_dx(rot)])
    r_pres = _rule(e, [{"address": f"/sensors/{pres}/state/presence", "operator": "dx"}])
    r_dark = _rule(e, [{"address": f"/sensors/{lvl}/state/dark", "operator": "dx"}])
    dim = f"{DEFAULT_BASE}/{RWL}"

    # RWL022: press, hold x2, hold_release (each its own buttonevent and its own rule evaluation)
    for action, code, n in (("on_press", 1000, 1), ("on_hold", 1001, 2), ("on_hold", 1001, 3),
                            ("on_hold_release", 1003, 4), ("off_press_release", 4002, 5)):
        z.pub(dim, {"action": action, "battery": 87, "linkquality": 60})
        assert _pump_until(e, lambda: _intents(e, r_sw) == n, 5), (action, _st(e, sw))
        assert _st(e, sw)["buttonevent"] == code, (action, _st(e, sw))
    assert e.res["sensors"][sw]["config"]["battery"] == 87

    # RDM002 rotary: a right step then a left fast rotate
    z.pub(f"{DEFAULT_BASE}/{DIAL}", {"action": "dial_rotate_right_step", "action_type": "step", "action_time": 5,
                                     "action_direction": "right", "battery": 70})
    assert _pump_until(e, lambda: _intents(e, r_rot) == 1, 5), _st(e, rot)
    assert (_st(e, rot)["rotaryevent"], _st(e, rot)["expectedrotation"]) == (1, 20)
    z.pub(f"{DEFAULT_BASE}/{DIAL}", {"action": "dial_rotate_left_fast", "action_type": "rotate", "action_time": 106,
                                     "action_direction": "left", "battery": 70})
    assert _pump_until(e, lambda: _intents(e, r_rot) == 2, 5), _st(e, rot)
    assert (_st(e, rot)["rotaryevent"], _st(e, rot)["expectedrotation"]) == (2, -424)
    assert _st(e, _sid(e, DIAL, "switch"))["buttonevent"] is None  # a rotation never touches the buttons

    # SML003 combined report: presence + light level in one message, temperature carried but not ingested
    z.pub(f"{DEFAULT_BASE}/{SML3}", {"occupancy": True, "illuminance": 45, "illuminance_raw": 16500,
                                     "temperature": 21.37, "battery": 90, "linkquality": 70})
    assert _pump_until(e, lambda: _intents(e, r_pres) == 1 and _intents(e, r_dark) == 1, 5)
    assert _st(e, pres)["presence"] is True
    assert (_st(e, lvl)["lightlevel"], _st(e, lvl)["dark"], _st(e, lvl)["daylight"]) == (16500, False, False)
    z.pub(f"{DEFAULT_BASE}/{SML3}", {"occupancy": True, "illuminance": 45, "illuminance_raw": 16500,
                                     "temperature": 21.52, "battery": 90, "linkquality": 70})  # cached re-send
    _pump_until(e, lambda: False, 1.0)
    assert _intents(e, r_pres) == 1 and _intents(e, r_dark) == 1
    z.pub(f"{DEFAULT_BASE}/{SML3}", {"occupancy": False, "illuminance": 31, "illuminance_raw": 15000,
                                     "temperature": 21.52, "battery": 90, "linkquality": 70})
    assert _pump_until(e, lambda: _intents(e, r_pres) == 2 and _intents(e, r_dark) == 2, 5)
    assert _st(e, pres)["presence"] is False and _st(e, lvl)["dark"] is True
    assert not any("temperature" in s["state"] for s in e.res["sensors"].values())
    assert e.counters["ingest_unknown"] == 0


def test_real_reconnect_loses_the_gap_and_resumes(rig: tuple[Any, Any, Client]) -> None:
    """A broker-side drop of the engine's connection (session takeover under its client id): the gate shuts, a
    press published while the engine is off the broker is never delivered (clean session), paho reconnects by
    itself, the gate re-opens, and the next live press fires exactly once."""
    e, t, z = rig
    sw = _sid(e, RWL, "switch")
    rid = _rule(e, [_dx(sw)])
    z.pub(f"{DEFAULT_BASE}/{RWL}", {"action": "on_press", "battery": 87})
    assert _pump_until(e, lambda: _intents(e, rid) == 1, 5)

    states: list[bool] = []
    held = threading.Event()
    thief = paho.Client(CallbackAPIVersion.VERSION2, client_id=t._cid, clean_session=True, protocol=paho.MQTTv311)
    thief.username_pw_set("engine", PW["engine"])
    thief.on_connect = lambda *a, **k: held.set()
    thief.connect(t.host, t.port, 30)
    thief.loop_start()
    try:
        assert held.wait(10), "takeover connect"
        assert _pump_until(e, lambda: e.gate() is not None, 5), "the engine saw its connection drop"
        states.append(e.mqtt_connected)
        z.pub(f"{DEFAULT_BASE}/{RWL}", {"action": "off_press", "battery": 87})  # while the engine is off: lost
        time.sleep(0.3)
    finally:
        thief.loop_stop()
        thief.disconnect()
    assert _pump_until(e, lambda: e.gate() is None, 30), e.gate()  # paho reconnected on its own
    assert states == [False]
    assert _intents(e, rid) == 1 and _st(e, sw)["buttonevent"] == 1000, _st(e, sw)  # the gap press never arrived
    z.pub(f"{DEFAULT_BASE}/{RWL}", {"action": "up_press_release", "battery": 87})
    assert _pump_until(e, lambda: _intents(e, rid) == 2, 5), _st(e, sw)
    _pump_until(e, lambda: False, 0.5)
    assert _intents(e, rid) == 2 and _st(e, sw)["buttonevent"] == 2002
