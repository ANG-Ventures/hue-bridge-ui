"""`WriteKind.device_config` through the writer and `DirectControl`.

One op per device_config row is accepted, receipted with a pre-image of exactly the keys written and reverted
back to it; one off-table key per row is refused SHAPE `device_config_key` with nothing sent; an `ours`
CLIP sensor's `config {on}` stays `structural`; the revert pre-flight refuses on divergence.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable
from typing import Any

import pytest

from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.ownership import Ownership, WriteKind, classify, permitted
from hue_bridge_ui.core.receipts import OpKind, OpOutcome
from hue_bridge_ui.core.tag import tag_of
from hue_bridge_ui.writer import writer as writer_mod
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import Code, WriteFailed, WriteRefused
from hue_bridge_ui.writer.writer import Op, Plan
from tests.writer.conftest import WRig

B = DEV_BRIDGE
LIGHT = "8"
PRESENCE, LIGHTLEVEL, TEMPERATURE, WALL, DIMMER = "3", "4", "5", "18", "60"
# verb held in a name: these tests classify, they send nothing themselves (tests/test_exemptions.py)
PUT = "PUT"


def dc(r: WRig) -> DirectControl:
    return DirectControl({B: r.w}, principal="ace")


def _op(addr: Address, body: dict[str, Any]) -> Plan:
    return Plan(B, "c6", (Op(OpKind.modify, addr, body, expect_tag=None),))


def _snap(r: WRig) -> str:
    return json.dumps({k: r.fb.dump[k] for k in ("lights", "sensors")}, sort_keys=True)


# one op per device_config row: (address, body, where the value lands in the dump)
ROWS: list[tuple[str, Address, dict[str, Any], Callable[[dict[str, Any]], Any]]] = [
    ("light name", Address(Class.lights, LIGHT), {"name": "Test closet"}, lambda d: d["lights"][LIGHT]["name"]),
    ("light startup", Address(Class.lights, LIGHT, ("config",)), {"startup": {"mode": "safety"}},
     lambda d: d["lights"][LIGHT]["config"]["startup"]["mode"]),
    ("light startup custom", Address(Class.lights, LIGHT, ("config",)),
     {"startup": {"mode": "custom", "customsettings": {"bri": 100, "ct": 300}}},
     lambda d: d["lights"][LIGHT]["config"]["startup"]["mode"]),
    ("presence", Address(Class.sensors, PRESENCE, ("config",)), {"sensitivity": 3, "ledindication": True, "on": False},
     lambda d: {k: d["sensors"][PRESENCE]["config"][k] for k in ("sensitivity", "ledindication", "on")}),
    ("lightlevel", Address(Class.sensors, LIGHTLEVEL, ("config",)), {"tholddark": 9000, "tholdoffset": 5000},
     lambda d: {k: d["sensors"][LIGHTLEVEL]["config"][k] for k in ("tholddark", "tholdoffset")}),
    ("wall mode", Address(Class.sensors, WALL, ("config",)), {"devicemode": "dualrocker"},
     lambda d: d["sensors"][WALL]["config"]["devicemode"]),
    ("sensor name", Address(Class.sensors, PRESENCE), {"name": "Test hall"}, lambda d: d["sensors"][PRESENCE]["name"]),
]


@pytest.mark.parametrize("row", ROWS, ids=[r[0] for r in ROWS])
def test_each_66_row_writes_receipts_and_reverts(wrig: WRig, row: Any) -> None:
    _, addr, body, read = row
    if "customsettings" in body.get("startup", {}):
        wrig.fb.dump["lights"][LIGHT]["config"]["startup"]["customsettings"] = {"bri": 20, "ct": 400}
    before, pre_val = _snap(wrig), read(wrig.fb.dump)
    r = wrig.w.execute(_op(addr, body), principal="ace")
    (op,) = r.ops
    assert op.kind is OpKind.modify and op.outcome is OpOutcome.ok, op
    assert op.pre_image is not None and read(wrig.fb.dump) != pre_val
    assert [w[:2] for w in wrig.fb.writes] == [(PUT, "/" + "/".join((addr.cls.value, addr.id, *addr.subpath)))]
    wrig.w.revert(r.receipt_id, principal="ace")
    assert read(wrig.fb.dump) == pre_val
    assert _snap(wrig) == before


def test_startup_revert_writes_back_only_the_subkeys_written(wrig: WRig) -> None:
    st = wrig.fb.dump["lights"][LIGHT]["config"]["startup"]
    assert st == {"mode": "powerfail", "configured": True}
    r = dc(wrig).set_startup(B, LIGHT, mode="safety")
    assert r.ops[0].written == frozenset({"config.startup.mode"})
    dc(wrig).revert(B, r.receipt_id)
    assert wrig.fb.writes[-1][1:3] == ("/lights/8/config", {"startup": {"mode": "powerfail"}})
    assert wrig.fb.dump["lights"][LIGHT]["config"]["startup"] == {"mode": "powerfail", "configured": True}


# one off-table key per row -> SHAPE device_config_key, nothing sent, nothing changed
OFF_TABLE: list[tuple[str, Address, dict[str, Any]]] = [
    ("light name+modelid", Address(Class.lights, LIGHT), {"name": "x", "modelid": "y"}),
    ("light config archetype", Address(Class.lights, LIGHT, ("config",)), {"archetype": "sultanbulb"}),
    ("startup extra subkey", Address(Class.lights, LIGHT, ("config",)), {"startup": {"mode": "custom", "x": 1}}),
    ("startup custom hue", Address(Class.lights, LIGHT, ("config",)),
     {"startup": {"mode": "custom", "customsettings": {"bri": 5, "hue": 100}}}),
    ("presence alert", Address(Class.sensors, PRESENCE, ("config",)), {"sensitivity": 1, "alert": "select"}),
    ("lightlevel on", Address(Class.sensors, LIGHTLEVEL, ("config",)), {"on": False}),
    ("wall battery", Address(Class.sensors, WALL, ("config",)), {"devicemode": "dualrocker", "battery": 1}),
    ("sensor name+type", Address(Class.sensors, PRESENCE), {"name": "x", "type": "CLIPGenericFlag"}),
    ("temperature has no row", Address(Class.sensors, TEMPERATURE, ("config",)), {"on": False}),
    ("dimmer has no config row", Address(Class.sensors, DIMMER, ("config",)), {"on": False}),
]


@pytest.mark.parametrize("row", OFF_TABLE, ids=[r[0] for r in OFF_TABLE])
def test_off_table_key_refused_shape(wrig: WRig, row: Any) -> None:
    _, addr, body = row
    before, n = _snap(wrig), len(wrig.fb.writes)
    with pytest.raises(WriteRefused) as e:
        wrig.w.execute(_op(addr, body), principal="ace")
    assert (e.value.code, e.value.reason) == (Code.SHAPE, "device_config_key"), e.value
    assert len(wrig.fb.writes) == n and _snap(wrig) == before


def test_device_config_never_a_delete_or_state(wrig: WRig) -> None:
    n = len(wrig.fb.writes)
    with pytest.raises(WriteRefused) as e:  # a ZLL sensor's state stays refused, never device_config
        wrig.w.execute(_op(Address(Class.sensors, PRESENCE, ("state",)), {"presence": True}), principal="ace")
    assert e.value.code is Code.OWNERSHIP and e.value.reason == "shared_unowned_state"
    with pytest.raises(WriteRefused) as e:
        wrig.w.execute(Plan(B, "c6", (Op(OpKind.delete, Address(Class.lights, LIGHT), expect_tag=None),)),
                       principal="ace", confirm="delete /lights/8")
    assert e.value.code is Code.OWNERSHIP and e.value.reason == "shared_unowned_delete"
    with pytest.raises(WriteRefused) as e:  # a group is shared_unowned but not a device
        wrig.w.execute(_op(Address(Class.groups, "82"), {"name": "x"}), principal="ace")
    assert e.value.reason == "shared_unowned_structural"
    assert len(wrig.fb.writes) == n


def test_foreign_clip_and_daylight_config_refused(wrig: WRig) -> None:
    """Sensor-config writes against the bridge's Daylight sensor and a foreign CLIP sensor -> OWNERSHIP."""
    sensors = wrig.fb.dump["sensors"]
    daylight = next(i for i, s in sensors.items() if s.get("type") == "Daylight")
    clip = next(i for i, s in sensors.items() if str(s.get("type", "")).startswith("CLIP"))
    for sid, body in ((daylight, {"on": False}), (clip, {"on": False}), (clip, {"sensitivity": 1})):
        n = len(wrig.fb.writes)
        with pytest.raises(WriteRefused) as e:
            wrig.w.execute(_op(Address(Class.sensors, sid, ("config",)), body), principal="ace")
        assert e.value.code is Code.OWNERSHIP and e.value.reason == "foreign_structural", (sid, e.value)
        assert len(wrig.fb.writes) == n


def test_ours_clip_config_on_stays_structural(wrig: WRig) -> None:
    """An `ours` CLIP sensor's `config {on}` (the compiler's) is structural, not device_config, and passes."""
    made = wrig.w.execute(Plan(B, "c6", (Op(OpKind.create, Address(Class.sensors, "$ref:m"),
                                            {"name": "c6 mem", "type": "CLIPGenericFlag", "modelid": "m",
                                             "swversion": "1", "uniqueid": "c6-mem", "manufacturername": "Hue Bridge UI"}),)),
                          principal="ace")
    sid = made.ops[0].addr.id
    res = wrig.w._snapshot()[(Class.sensors, sid)]
    own = classify(res, wrig.w.ctx({})).ownership
    assert own is Ownership.ours
    assert not writer_mod.is_device_config(own, PUT, Address(Class.sensors, sid, ("config",)), res.body)
    seen: list[WriteKind] = []
    real = permitted

    def spy(o: Ownership, k: WriteKind, s: tuple[str, ...], *, cls: Class) -> bool:
        seen.append(k)
        return real(o, k, s, cls=cls)
    tag = tag_of(res)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(writer_mod, "permitted", spy)
        r = wrig.w.execute(Plan(B, "c6", (Op(OpKind.modify, Address(Class.sensors, sid, ("config",)), {"on": False},
                                             expect_tag=tag),)), principal="ace")
    assert seen == [WriteKind.structural] and r.ops[0].outcome is OpOutcome.ok


def test_revert_refuses_on_divergence(wrig: WRig) -> None:
    """Someone else changed the setting after us -> the revert writes nothing."""
    r = dc(wrig).set_motion_config(B, PRESENCE, sensitivity=3)
    wrig.fb.dump["sensors"][PRESENCE]["config"]["sensitivity"] = 4  # the Hue app moved it
    n = len(wrig.fb.writes)
    with pytest.raises(WriteRefused) as e:
        dc(wrig).revert(B, r.receipt_id)
    assert e.value.code is Code.DIVERGED and len(wrig.fb.writes) == n


def _sleep_here(monkeypatch: pytest.MonkeyPatch, fn: Callable[[float], Any]) -> None:
    """Patch the writer's `time.sleep` for the calling thread only. `time` is the process-wide module, and a thread
    another test left running (the engine's SSE handler from test_v2_and_eventstream_over_tls polls every 0.2 s
    until its client's socket write fails) must keep its real sleep, not land in this test's record."""
    real, me = time.sleep, threading.get_ident()
    monkeypatch.setattr(writer_mod.time, "sleep", lambda s: fn(s) if threading.get_ident() == me else real(s))


# MEASURED on a bridge: the revert 2.3 s after a ledindication write
BUSY = [{"error": {"address": "/sensors/3/config", "description": "change already in progress for parameter "
                   "ledindication", "type": 10}}]


def _busy(wrig: WRig, monkeypatch: pytest.MonkeyPatch, times: int, reply: Any = None) -> list[float]:
    """The next `times` PUTs are refused whole with `reply` (default: the measured type-10 envelope) and
    never reach the bridge; returns the writer's recorded sleeps."""
    from hue_bridge_ui.writer.session import BridgeRejected

    send, left, slept = wrig.w._session.send, [times], []

    def refusing(method: str, path: str, body: Any = None) -> Any:
        if method == PUT and left[0] > 0:
            left[0] -= 1
            raise BridgeRejected(method, path, BUSY if reply is None else reply)
        return send(method, path, body)
    monkeypatch.setattr(wrig.w._session, "send", refusing)
    _sleep_here(monkeypatch, slept.append)
    return slept


def test_device_revert_retries_change_in_progress(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The revert of a ZLL config write the bridge is still applying gets error 10; the writer
    resends it (bounded backoff) and the revert lands."""
    c = dc(wrig)
    before = dict(wrig.fb.dump["sensors"][PRESENCE]["config"])
    r = c.set_motion_config(B, PRESENCE, ledindication=not before["ledindication"])
    slept = _busy(wrig, monkeypatch, 2)
    rv = c.revert(B, r.receipt_id)
    assert rv.ops[0].outcome is OpOutcome.ok and slept == [10.0, 10.0]
    assert wrig.fb.dump["sensors"][PRESENCE]["config"]["ledindication"] == before["ledindication"]


def test_device_busy_retry_is_bounded(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    c = dc(wrig)
    r = c.set_motion_config(B, PRESENCE, ledindication=True)
    slept = _busy(wrig, monkeypatch, 99)
    with pytest.raises(WriteFailed, match="change already in progress"):
        c.revert(B, r.receipt_id)
    assert slept == [10.0] * 6  # 7 sends, then the refusal surfaces


def test_other_rejections_are_not_retried(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Only an envelope that is ALL type-10 is resent; any other error is the bridge's answer."""
    c = dc(wrig)
    r = c.set_motion_config(B, PRESENCE, ledindication=True)
    other = [{"error": {"address": "/sensors/3/config/ledindication", "description": "x", "type": 7}}]
    slept = _busy(wrig, monkeypatch, 1, other)
    with pytest.raises(WriteFailed):
        c.revert(B, r.receipt_id)
    assert slept == []


def test_control_methods_validate_and_reach_the_writer(wrig: WRig) -> None:
    c = dc(wrig)
    assert c.rename_light(B, LIGHT, "Closet test").ops[0].addr == Address(Class.lights, LIGHT)
    assert c.set_lightlevel_config(B, LIGHTLEVEL, tholddark=12000).ops[0].outcome is OpOutcome.ok
    assert c.set_wall_mode(B, WALL, "dualpushbutton").ops[0].outcome is OpOutcome.ok
    assert c.rename_sensor(B, PRESENCE, "Hall test").ops[0].outcome is OpOutcome.ok
    n = len(wrig.fb.writes)
    cases: tuple[tuple[Callable[[], Any], str], ...] = (
        (lambda: c.rename_light(B, LIGHT, "x" * 33), "name_length"),
        (lambda: c.set_startup(B, LIGHT, mode="disco"), "startup_mode"),
        (lambda: c.set_startup(B, LIGHT, mode="safety", customsettings={"bri": 3}), "customsettings_mode"),
        (lambda: c.set_motion_config(B, PRESENCE, sensitivity=5), "sensitivity_range"),
        (lambda: c.set_motion_config(B, LIGHTLEVEL, sensitivity=1), "device_type"),
        (lambda: c.set_motion_config(B, PRESENCE), "empty_config"),
        (lambda: c.set_wall_mode(B, WALL, "tripleflip"), "devicemode"),
        (lambda: c.set_wall_mode(B, DIMMER, "singlerocker"), "not_a_wall_module"),
    )
    for fn, reason in cases:
        with pytest.raises(WriteRefused) as e:
            fn()
        assert e.value.reason == reason, (reason, e.value)
    assert len(wrig.fb.writes) == n


def test_permit_arm_is_load_bearing() -> None:
    """Mutation check: without the shared_unowned device_config arm, a device_config write is refused."""
    assert permitted(Ownership.shared_unowned, WriteKind.device_config, ("config",), cls=Class.sensors)
    assert not permitted(Ownership.shared_unowned, WriteKind.structural, ("config",), cls=Class.sensors)


def test_write_time_reclassification_refuses_a_swapped_target(wrig: WRig) -> None:
    """Validated as a shared_unowned ZLL sensor, but by write time the id holds a
    foreign CLIP sensor (no tag either side). The write-time read re-classifies: refused, nothing sent."""
    c = dc(wrig)
    real = wrig.w._pre_image
    swapped = {"name": "foreign mem", "type": "CLIPGenericFlag", "uniqueid": "foreign-1",
               "state": {"flag": False}, "config": {"on": True, "reachable": True}}

    def swap(addr: Address) -> Any:
        if addr.resource == Address(Class.sensors, PRESENCE):
            wrig.fb.dump["sensors"][PRESENCE] = json.loads(json.dumps(swapped))
        return real(addr)
    n = len(wrig.fb.writes)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(wrig.w, "_pre_image", swap)
        with pytest.raises(WriteFailed) as e:  # refused inside the plan: it closes with an empty receipt
            c.set_motion_config(B, PRESENCE, ledindication=True)
    assert "foreign_structural" in str(e.value) and "at write time" in str(e.value), e.value
    assert len(wrig.fb.writes) == n and wrig.fb.dump["sensors"][PRESENCE] == swapped


def test_revert_refuses_when_the_device_was_replaced(wrig: WRig) -> None:
    """A revert never restores settings onto a different physical device at the same
    id (re-paired): its `uniqueid` differs from the receipt's post-image -> DIVERGED, nothing written."""
    c = dc(wrig)
    r = c.set_motion_config(B, PRESENCE, ledindication=True)
    wrig.fb.dump["sensors"][PRESENCE]["uniqueid"] = "00:17:88:01:ff:ff:ff:ff-02-0406"
    n = len(wrig.fb.writes)
    with pytest.raises(WriteRefused) as e:
        c.revert(B, r.receipt_id)
    assert e.value.code is Code.DIVERGED and "uniqueid" in e.value.detail, e.value
    assert len(wrig.fb.writes) == n


@pytest.mark.parametrize("mode", [["safety"], {"m": 1}, 3, None])
def test_startup_mode_type_is_refused_shape(wrig: WRig, mode: Any) -> None:
    """A non-string mode (an unhashable JSON list) is a SHAPE refusal, not a 500."""
    with pytest.raises(WriteRefused) as e:
        dc(wrig).set_startup(B, LIGHT, mode=mode)
    assert e.value.code is Code.SHAPE and e.value.reason == "startup_mode"


def test_write_time_refuses_a_repaired_light_at_the_same_id(wrig: WRig) -> None:
    """After `_validate`, light 8 is replaced by another light (another uniqueid) at the
    same id. Both are shared_unowned lights with no tag; the uniqueid pin refuses the rename, nothing sent."""
    real = wrig.w._pre_image

    def swap(addr: Address) -> Any:
        if addr.resource == Address(Class.lights, LIGHT):
            wrig.fb.dump["lights"][LIGHT]["uniqueid"] = "00:17:88:01:ff:ff:ff:ff-0b"
        return real(addr)
    n = len(wrig.fb.writes)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(wrig.w, "_pre_image", swap)
        with pytest.raises(WriteFailed) as e:
            dc(wrig).rename_light(B, LIGHT, "Desk")
    assert "identity_mismatch" in str(e.value) and "uniqueid" in str(e.value), e.value
    assert len(wrig.fb.writes) == n


def test_revert_inverse_pins_the_device_after_preflight(wrig: WRig) -> None:
    """Preflight passes, then the sensor is re-paired (new uniqueid) before the inverse
    runs: the inverse op carries the receipt's uniqueid and is refused, the replacement is not written."""
    r = dc(wrig).set_motion_config(B, PRESENCE, ledindication=True)
    inv = wrig.w.inverse(wrig.w.store.get(r.receipt_id))  # type: ignore[arg-type]
    assert [o.expect_uniqueid for o in inv.ops] == [wrig.fb.dump["sensors"][PRESENCE]["uniqueid"]]
    real = wrig.w.preflight

    def then_swap(receipt: Any) -> Any:
        out = real(receipt)
        wrig.fb.dump["sensors"][PRESENCE]["uniqueid"] = "00:17:88:01:ff:ff:ff:ff-02-0406"
        return out
    n = len(wrig.fb.writes)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(wrig.w, "preflight", then_swap)
        with pytest.raises(WriteRefused) as e:
            dc(wrig).revert(B, r.receipt_id)
    assert e.value.reason == "identity_mismatch" and len(wrig.fb.writes) == n
    assert wrig.fb.dump["sensors"][PRESENCE]["config"]["ledindication"] is True


@pytest.mark.parametrize("custom,member", [({"bri": 100}, "ct"),
                                           ({"bri": 100, "ct": 300, "xy": [0.3, 0.3]}, "xy")])
def test_customsettings_member_change_is_refused(wrig: WRig, custom: Any, member: str) -> None:
    wrig.fb.dump["lights"][LIGHT]["config"]["startup"]["customsettings"] = {"bri": 20, "ct": 400}
    before = _snap(wrig)
    with pytest.raises(WriteRefused) as e:
        dc(wrig).set_startup(B, LIGHT, mode="custom", customsettings=custom)
    assert e.value.code is Code.SHAPE and member in e.value.detail
    assert not wrig.fb.writes and _snap(wrig) == before


def test_physical_sensor_tag_like_name_is_refused(wrig: WRig) -> None:
    with pytest.raises(WriteRefused) as e:
        dc(wrig).rename_sensor(B, PRESENCE, "Hall ha:ABCDEF")
    assert e.value.code is Code.SHAPE
    assert not wrig.fb.writes


def test_physical_sensor_rename_never_replaces_a_tag(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A physical sensor whose CURRENT name ends in
    a tag-like suffix is not renamed at all. Its inverse would have to write that suffix back, which the
    device_config name check refuses, so the rename could never be undone. Refused before anything is sent; no tag placed."""
    real = writer_mod.place_tag
    calls: list[Any] = []

    def spy(*args: Any) -> Any:
        calls.append(args)
        return real(*args)

    wrig.fb.dump["sensors"][PRESENCE]["name"] = "Hall ha:ABCDEF"
    before = _snap(wrig)
    monkeypatch.setattr(writer_mod, "place_tag", spy)
    with pytest.raises(WriteRefused) as e:
        dc(wrig).rename_sensor(B, PRESENCE, "Hall")
    assert (e.value.code, e.value.reason) == (Code.SHAPE, "device_config_key"), e.value
    assert not calls and not wrig.fb.writes and _snap(wrig) == before


def test_empty_customsettings_on_a_device_without_them_is_refused(wrig: WRig) -> None:
    """`customsettings: {}` on a light that has none would create an object the inverse
    cannot remove. The member-set rule covers absence too: refused SHAPE, nothing sent."""
    assert "customsettings" not in wrig.fb.dump["lights"][LIGHT]["config"]["startup"]
    before = _snap(wrig)
    with pytest.raises(WriteRefused) as e:
        wrig.w.execute(_op(Address(Class.lights, LIGHT, ("config",)),
                           {"startup": {"mode": "custom", "customsettings": {}}}), principal="ace")
    assert (e.value.code, e.value.reason) == (Code.SHAPE, "device_config_key"), e.value
    assert not wrig.fb.writes and _snap(wrig) == before


def test_busy_retry_refuses_when_the_setting_moved_during_backoff(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The revert is refused type 10; during the backoff another app sets the value. The
    resend re-reads the device first and refuses (device_config_mismatch) instead of overwriting that edit."""
    from hue_bridge_ui.writer.session import BridgeRejected

    c = dc(wrig)
    r = c.set_motion_config(B, PRESENCE, sensitivity=3)
    send, left = wrig.w._session.send, [1]

    def refusing(method: str, path: str, body: Any = None) -> Any:
        if method == PUT and left[0] > 0:
            left[0] -= 1
            raise BridgeRejected(method, path, BUSY)
        return send(method, path, body)

    def other_app(_: float) -> None:
        wrig.fb.dump["sensors"][PRESENCE]["config"]["sensitivity"] = 2
    monkeypatch.setattr(wrig.w._session, "send", refusing)
    _sleep_here(monkeypatch, other_app)
    n = len(wrig.fb.writes)
    with pytest.raises(WriteFailed, match="device_config_mismatch"):
        c.revert(B, r.receipt_id)
    assert wrig.fb.dump["sensors"][PRESENCE]["config"]["sensitivity"] == 2 and len(wrig.fb.writes) == n


def test_customsettings_partial_ack_reverts_only_the_accepted_member(wrig: WRig,
                                                                     monkeypatch: pytest.MonkeyPatch) -> None:
    """The bridge takes `customsettings.bri` and refuses
    `ct`; another app sets ct=350 before our readback. The receipt claims bri only, and the revert puts bri
    back while leaving the other app's ct (the whole object is sent, unwritten members at their post value)."""
    from hue_bridge_ui.writer.session import BridgeRejected

    st = wrig.fb.dump["lights"][LIGHT]["config"]["startup"]
    st.update({"mode": "custom", "customsettings": {"bri": 80, "ct": 300}})
    send = wrig.w._session.send
    base = f"/lights/{LIGHT}/config/config/startup"

    def partial(method: str, path: str, body: Any = None) -> Any:
        wrig.w._session.send = send  # once
        st["customsettings"] = {"bri": 100, "ct": 350}  # bri ours; ct the other app's
        raise BridgeRejected(method, path, [
            {"success": {f"{base}/mode": "custom"}},
            {"success": {f"{base}/customsettings/bri": 100}},
            {"error": {"type": 7, "address": f"{base}/customsettings/ct", "description": "invalid value"}}])
    monkeypatch.setattr(wrig.w._session, "send", partial)
    with pytest.raises(WriteFailed) as e:
        dc(wrig).set_startup(B, LIGHT, mode="custom", customsettings={"bri": 100, "ct": 153})
    rec = wrig.w.store.get(e.value.receipt_id)
    assert rec is not None and rec.ops[0].outcome is OpOutcome.ok
    assert rec.ops[0].written == frozenset({"config.startup.mode", "config.startup.customsettings.bri"})
    dc(wrig).revert(B, e.value.receipt_id)
    assert wrig.fb.writes[-1][1:3] == (f"/lights/{LIGHT}/config", {"startup": {"customsettings": {"bri": 80, "ct": 350}}})
    assert st["customsettings"] == {"bri": 80, "ct": 350}


def test_forced_revert_of_an_unverified_device_op_restores_it(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The rename lands but its readback fails, so the op is `unknown` with
    no post-image. The typed-force revert builds its inverse without one (no KeyError) and restores the name;
    the uniqueid pin still applies."""
    from hue_bridge_ui.bridge.client import BridgeError

    pre = wrig.fb.dump["lights"][LIGHT]["name"]
    real, calls = wrig.w._pre_image, [0]

    def flaky(addr: Address) -> Any:
        calls[0] += 1
        if calls[0] == 2:  # the post-write readback
            raise BridgeError("read timeout")
        return real(addr)
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(wrig.w, "_pre_image", flaky)
        with pytest.raises(WriteFailed) as e:
            dc(wrig).rename_light(B, LIGHT, "Changed")
    rid = e.value.receipt_id
    rec = wrig.w.store.get(rid)
    assert rec is not None and rec.ops[0].outcome is OpOutcome.unknown and rec.ops[0].post_image is None
    inv = wrig.w.inverse(rec, include_unknown=True)
    assert [(o.body, o.expect_device_config) for o in inv.ops] == [({"name": pre}, None)]
    assert inv.ops[0].expect_uniqueid == wrig.fb.dump["lights"][LIGHT]["uniqueid"]
    wrig.w.revert(rid, principal="ace", force=True, confirm=f"force {rid}")
    assert wrig.fb.dump["lights"][LIGHT]["name"] == pre


def test_device_config_cycle_reverts_a_write_that_raised_writefailed(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The live device_config `_cycle`'s write lands but its response is lost, so the writer
    raises WriteFailed with a receipt. The test itself puts the device back (an ordinary revert), and re-raises;
    the session finalizer (`restore_on_exit`) then finds nothing to do.

    Scope: this covers a write the writer CONFIRMED (`ok`). An op the writer records `unknown` (its confirming
    readback failed too) cannot be ordinary-reverted: the writer refuses it with `receipt_outcome_unknown`, by
    design. `_cycle` then raises that refusal with the original WriteFailed chained, and `restore_on_exit` stays
    the net for that case."""
    from types import SimpleNamespace

    from hue_bridge_ui.bridge.client import BridgeError
    from tests.e2e.conftest import restore_on_exit
    from tests.e2e.test_c6_device_config import _cycle

    pre = wrig.fb.dump["lights"][LIGHT]["name"]
    send = wrig.w._session.send

    def dropped(method: str, path: str, body: Any = None) -> Any:
        out = send(method, path, body)
        if method == PUT:
            monkeypatch.setattr(wrig.w._session, "send", send)  # once
            raise BridgeError("read timeout")  # applied on the bridge; the answer never arrives
        return out
    monkeypatch.setattr(wrig.w._session, "send", dropped)
    rig = SimpleNamespace(w=wrig.w, proxy=None, tier="offline")
    with pytest.raises(WriteFailed) as e:
        _cycle(rig, lambda: dc(wrig).rename_light(B, LIGHT, "Closet test"),  # type: ignore[arg-type]
               lambda: wrig.fb.dump["lights"][LIGHT]["name"], f"/lights/{LIGHT}")
    rec = wrig.w.store.get(e.value.receipt_id)
    assert rec is not None and rec.ops[0].outcome is OpOutcome.ok  # the write did land
    assert wrig.fb.dump["lights"][LIGHT]["name"] == pre
    assert restore_on_exit(wrig.w, wrig.fb.dump["lights"][LIGHT]["state"]) == []


def test_forced_revert_of_a_diverged_device_op_pins_the_live_value(wrig: WRig) -> None:
    """Another app renamed the light after our rename. The typed-force revert is
    pinned to what the bridge showed at preflight (the other app's name), not the receipt's post-image, so it
    restores our pre-image instead of refusing `device_config_mismatch`."""
    pre = wrig.fb.dump["lights"][LIGHT]["name"]
    r = dc(wrig).rename_light(B, LIGHT, "Ours")
    wrig.fb.dump["lights"][LIGHT]["name"] = "Other app"
    rid = r.receipt_id
    with pytest.raises(WriteRefused) as e:
        wrig.w.revert(rid, principal="ace")
    assert e.value.reason == "preflight_diverged"
    wrig.w.revert(rid, principal="ace", force=True, confirm=f"force {rid}")
    assert wrig.fb.dump["lights"][LIGHT]["name"] == pre


def test_forced_revert_of_two_renames_pins_each_to_the_state_before_it(wrig: WRig) -> None:
    """One receipt renames the light twice (A->B, B->C); another app renames it D.
    The forced inverse runs C->B then B->A; the second op's expectation is what the first one leaves (B), not the
    live D, so the rollback completes instead of failing `device_config_mismatch` half way."""
    a = Address(Class.lights, LIGHT)
    pre = wrig.fb.dump["lights"][LIGHT]["name"]
    r = wrig.w.execute(Plan(B, "c6", (Op(OpKind.modify, a, {"name": "Step B"}, expect_tag=None),
                                      Op(OpKind.modify, a, {"name": "Step C"}, expect_tag=None))), principal="ace")
    assert [o.outcome for o in r.ops] == [OpOutcome.ok, OpOutcome.ok]
    wrig.fb.dump["lights"][LIGHT]["name"] = "Other app"
    rid = r.receipt_id
    wrig.w.revert(rid, principal="ace", force=True, confirm=f"force {rid}")
    assert wrig.fb.dump["lights"][LIGHT]["name"] == pre


def test_forced_revert_keeps_a_live_customsettings_member_it_never_wrote(wrig: WRig,
                                                                         monkeypatch: pytest.MonkeyPatch) -> None:
    """The receipt wrote `customsettings.bri` only (ct refused). After our write
    another app sets ct=400 and bri=90. The forced revert puts bri back and keeps the other app's live ct, not the
    ct of the receipt's post-image."""
    from hue_bridge_ui.writer.session import BridgeRejected

    st = wrig.fb.dump["lights"][LIGHT]["config"]["startup"]
    st.update({"mode": "custom", "customsettings": {"bri": 80, "ct": 300}})
    send = wrig.w._session.send
    base = f"/lights/{LIGHT}/config/config/startup"

    def partial(method: str, path: str, body: Any = None) -> Any:
        wrig.w._session.send = send  # once
        st["customsettings"] = {"bri": 100, "ct": 350}
        raise BridgeRejected(method, path, [
            {"success": {f"{base}/mode": "custom"}},
            {"success": {f"{base}/customsettings/bri": 100}},
            {"error": {"type": 7, "address": f"{base}/customsettings/ct", "description": "invalid value"}}])
    monkeypatch.setattr(wrig.w._session, "send", partial)
    with pytest.raises(WriteFailed) as e:
        dc(wrig).set_startup(B, LIGHT, mode="custom", customsettings={"bri": 100, "ct": 153})
    rid = e.value.receipt_id
    st["customsettings"] = {"bri": 90, "ct": 400}  # the other app, after our readback
    wrig.w.revert(rid, principal="ace", force=True, confirm=f"force {rid}")
    assert st["customsettings"] == {"bri": 80, "ct": 400}


@pytest.mark.parametrize("removed", [True, False])
def test_forced_revert_refuses_removed_written_customsettings_members(wrig: WRig,
                                                                     monkeypatch: pytest.MonkeyPatch,
                                                                     removed: bool) -> None:
    """A typed force overrides values, not device_config's exact-live-member-set authority."""
    st = wrig.fb.dump["lights"][LIGHT]["config"]["startup"]
    st.update({"mode": "custom", "customsettings": {"bri": 80, "ct": 300}})
    r = dc(wrig).set_startup(B, LIGHT, mode="custom", customsettings={"bri": 100, "ct": 350})
    rid = r.receipt_id
    st["customsettings"] = {"ct": 400} if removed else {"bri": 90, "ct": 400, "xy": [0.3, 0.3]}
    before = json.loads(json.dumps(st))
    rows = list(wrig.w.store.all_rows())
    sends = []
    send = wrig.w._session.send

    def record(method: str, path: str, body: Any = None) -> Any:
        sends.append((method, path, body))
        return send(method, path, body)

    monkeypatch.setattr(wrig.w._session, "send", record)
    if removed:
        with pytest.raises(WriteRefused) as e:
            wrig.w.revert(rid, principal="ace", force=True, confirm=f"force {rid}")
        assert e.value.reason == "customsettings_member_removed"
        assert "bri" in str(e.value)
        assert sends == []
        assert st == before
        assert list(wrig.w.store.all_rows()) == rows
        assert wrig.w.store.get(rid) == r
    else:
        wrig.w.revert(rid, principal="ace", force=True, confirm=f"force {rid}")
        assert sends
        assert st["customsettings"] == {"bri": 80, "ct": 300, "xy": [0.3, 0.3]}


def test_parent_startup_ack_keeps_answered_members() -> None:
    a = Address(Class.lights, LIGHT, ("config",))
    env = [{"success": {"/lights/8/config/startup": {"mode": "safety"}}}]
    assert writer_mod.accepted_body(a, {"startup": {"mode": "safety", "configured": False}}, env) == \
        {"startup": {"mode": "safety"}}


@pytest.mark.parametrize("status", [404, 429, 503])
def test_device_read_preserves_non_missing_errors(wrig: WRig, monkeypatch: pytest.MonkeyPatch, status: int) -> None:
    from hue_bridge_ui.bridge.client import BridgeError
    from hue_bridge_ui import control
    calls: list[int] = []

    def get(path: str) -> Any:
        calls.append(status)
        raise BridgeError(f"HTTP {status}")

    monkeypatch.setattr(wrig.w.reader, "get_class", get)
    monkeypatch.setattr(control, "bridge_read", lambda fn: writer_mod.bridge_read(fn, sleep=lambda _: None), raising=False)
    with pytest.raises(WriteRefused if status == 404 else BridgeError) as e:
        dc(wrig).rename_light(B, LIGHT, "Desk")
    if status == 404:
        assert e.value.code is Code.MISSING
    assert len(calls) == (5 if status == 429 else 1)


def test_accepted_body_reads_the_measured_doubled_config_echo() -> None:
    """Measured on a bridge: a v1 bridge answers PUT /lights/8/config at
    `/lights/8/config/config/startup/mode`. That is an answer for `startup.mode`."""
    a = Address(Class.lights, LIGHT, ("config",))
    env = [{"success": {"/lights/8/config/config/startup/mode": "safety"}}]
    assert writer_mod.accepted_body(a, {"startup": {"mode": "safety"}}, env) == {"startup": {"mode": "safety"}}
    assert writer_mod.accepted_body(a, {"startup": {"mode": "safety", "configured": False}}, env) == \
        {"startup": {"mode": "safety"}}


def test_accepted_body_keeps_only_answered_startup_subkeys() -> None:
    """A mixed envelope (mode accepted, configured refused) claims only `mode`, so a
    rejected sub-key is never recorded as ours nor reverted."""
    a = Address(Class.lights, LIGHT, ("config",))
    env = [{"success": {"/lights/8/config/startup/mode": "safety"}},
           {"error": {"type": 7, "address": "/lights/8/config/startup/configured", "description": "invalid value"}}]
    assert writer_mod.accepted_body(a, {"startup": {"mode": "safety", "configured": False}}, env) == \
        {"startup": {"mode": "safety"}}
    assert writer_mod.accepted_body(a, {"startup": {"configured": False}}, env[1:]) == {}


def test_parent_customsettings_ack_claims_only_its_members() -> None:
    """A parent `startup` success carrying customsettings {bri}
    claims bri, never the rejected ct."""
    a = Address(Class.lights, LIGHT, ("config",))
    body = {"startup": {"mode": "custom", "customsettings": {"bri": 100, "ct": 153}}}
    for env in ([{"success": {"/lights/8/config/startup": {"mode": "custom", "customsettings": {"bri": 100}}}},
                 {"error": {"type": 7, "address": "/lights/8/config/startup/customsettings/ct", "description": "x"}}],
                [{"success": {"/lights/8/config/startup/mode": "custom"}},
                 {"success": {"/lights/8/config/startup/customsettings": {"bri": 100}}}]):
        assert writer_mod.accepted_body(a, body, env) == {"startup": {"mode": "custom", "customsettings": {"bri": 100}}}


def test_busy_recheck_read_failure_is_a_refusal_not_a_settlement(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The only PUT was refused type 10; the re-read during the backoff fails;
    meanwhile another app set the requested value. The op is NOT settled from the bridge (it would claim the other
    app's value as ours): the plan fails with a refusal, the receipt holds no op, and nothing is reverted onto it."""
    from hue_bridge_ui.bridge.client import BridgeError
    from hue_bridge_ui.writer.session import BridgeRejected

    c = dc(wrig)
    cfg = wrig.fb.dump["sensors"][PRESENCE]["config"]
    cfg["sensitivity"] = 1
    send, real = wrig.w._session.send, wrig.w._pre_image
    state = {"put": 0, "fail_read": False}

    def refusing(method: str, path: str, body: Any = None) -> Any:
        if method == PUT and state["put"] == 0:
            state["put"] += 1
            raise BridgeRejected(method, path, BUSY)
        return send(method, path, body)

    def other_app(_: float) -> None:
        cfg["sensitivity"] = 3  # the value we asked for, set by someone else
        state["fail_read"] = True

    def read(addr: Address) -> Any:
        if state["fail_read"]:
            state["fail_read"] = False
            raise BridgeError("read timeout")
        return real(addr)
    monkeypatch.setattr(wrig.w._session, "send", refusing)
    _sleep_here(monkeypatch, other_app)
    monkeypatch.setattr(wrig.w, "_pre_image", read)
    with pytest.raises(WriteFailed, match="device_recheck_unread") as e:
        c.set_motion_config(B, PRESENCE, sensitivity=3)
    rec = wrig.w.store.get(e.value.receipt_id)
    assert rec is not None and rec.ops == ()
    assert state["put"] == 1 and cfg["sensitivity"] == 3
    # the journal says the op was REJECTED, never a lost PUT settled ok
    outs = [x.payload for x in wrig.w.journal.records()
            if x.kind.value == "outcome" and x.payload["receipt_id"] == e.value.receipt_id]
    assert outs and all(o["outcome"] != "ok" and o.get("rejected") is True for o in outs), outs
    n = len(wrig.fb.writes)
    with pytest.raises(WriteRefused):
        c.revert(B, e.value.receipt_id)
    assert len(wrig.fb.writes) == n and cfg["sensitivity"] == 3


class _Killed(BaseException):
    """The process dies (SIGKILL stand-in): nothing below the raise runs, no `finally` of the writer journals."""


def test_busy_rejection_is_journaled_before_the_backoff(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The PUT is refused whole (type 10) and the process dies in the
    backoff; meanwhile another app sets the value we asked for. The reopen reconciles the op as NOT applied (the
    journal said so before the sleep), so the other app's value is never recorded `ok` nor reverted."""
    from hue_bridge_ui.writer.session import BridgeRejected

    cfg = wrig.fb.dump["sensors"][PRESENCE]["config"]
    cfg["sensitivity"] = 1
    send, puts = wrig.w._session.send, [0]

    def refusing(method: str, path: str, body: Any = None) -> Any:
        if method == PUT:
            puts[0] += 1
            raise BridgeRejected(method, path, BUSY)
        return send(method, path, body)

    def killed_in_backoff(_: float) -> None:
        cfg["sensitivity"] = 3  # the other app, while we sleep
        raise _Killed
    monkeypatch.setattr(wrig.w._session, "send", refusing)
    _sleep_here(monkeypatch, killed_in_backoff)
    with pytest.raises(_Killed):
        dc(wrig).set_motion_config(B, PRESENCE, sensitivity=3)
    assert puts[0] == 1
    wrig.w.close()
    wrig.w = wrig.writer()  # reopen: reconcile runs
    (r,) = wrig.w.recovered
    assert r.ops == (), r.ops  # not applied: nothing of the other app's is ours
    n = len(wrig.fb.writes)
    with pytest.raises(WriteRefused):
        wrig.w.revert(r.receipt_id, principal="ace")
    assert len(wrig.fb.writes) == n and cfg["sensitivity"] == 3


def test_busy_resend_rearms_the_intent(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The rejected-marker never survives a resend: a crash after the resend (which may have landed) reconciles
    from the bridge, as any intent without an outcome does."""
    from hue_bridge_ui.writer.journal import pending_plans
    from hue_bridge_ui.writer.session import BridgeRejected

    send, puts = wrig.w._session.send, [0]

    def refusing_then_dying(method: str, path: str, body: Any = None) -> Any:
        if method == PUT:
            puts[0] += 1
            if puts[0] == 1:
                raise BridgeRejected(method, path, BUSY)
            send(method, path, body)
            raise _Killed  # the resend landed, the process died before its outcome
        return send(method, path, body)
    monkeypatch.setattr(wrig.w._session, "send", refusing_then_dying)
    _sleep_here(monkeypatch, lambda _: None)
    with pytest.raises(_Killed):
        dc(wrig).set_motion_config(B, PRESENCE, sensitivity=3)
    (plan,) = pending_plans(wrig.w.journal).values()
    assert plan["outcomes"] == {}, plan["outcomes"]
    wrig.w.close()
    wrig.w = wrig.writer()
    (r,) = wrig.w.recovered
    assert [o.outcome for o in r.ops] == [OpOutcome.ok]


def test_device_config_subset_grade_keeps_write_accounting(monkeypatch: pytest.MonkeyPatch) -> None:
    """An offline subset run is graded on its own cases, but an unexplained write still fails it;
    a subset that passed and accounted for every write is green."""
    from types import SimpleNamespace

    from tests.e2e import rig
    from tests.e2e import test_c6_device_config as c6

    item = SimpleNamespace(name="test_device_config_light_rename_readback_revert")
    session = SimpleNamespace(items=[item])
    base = {"tier": "offline", "passed": ["light_rename"], "restored": True, "pid": 1}
    monkeypatch.setattr(rig, "RESULTS", {"device_config": {**base, "unexplained": []}})
    assert c6.finish_device_config(session, 0)
    monkeypatch.setattr(rig, "RESULTS", {"device_config": {**base, "unexplained": ["PUT /lights/8 foreign"]}})
    assert not c6.finish_device_config(session, 0)
