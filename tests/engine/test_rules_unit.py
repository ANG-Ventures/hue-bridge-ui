"""Engine rule semantics, unit level. Each test names the mutation canary it guards (mutants.sh)."""

from __future__ import annotations

from typing import Any

from tests.engine.conftest import Rig

_MEM = {"type": "CLIPGenericStatus", "modelid": "m", "manufacturername": "m", "swversion": "1"}
_SW = {"type": "CLIPSwitch", "modelid": "m", "manufacturername": "m", "swversion": "1"}


def _sensor(r: Rig, body: dict[str, Any], uid: str) -> str:
    return str(r.write("POST", "/sensors", {"name": uid, "uniqueid": uid, **body})[0]["success"]["id"])


def _rule(r: Rig, name: str, conds: list[dict[str, Any]], acts: list[dict[str, Any]]) -> str:
    return str(r.write("POST", "/rules", {"name": name, "conditions": conds, "actions": acts})[0]["success"]["id"])


def _fired(r: Rig) -> list[str]:
    return [rid for _, rid in r.e.fired]


def test_dx_only_on_change(rig: Rig) -> None:
    """canary `dx-true-on-unchanged`: a rule needing `dx` on A does not fire when only B changes."""
    r = rig
    a = _sensor(r, {**_MEM, "state": {"status": 0}}, "a")
    b = _sensor(r, {**_MEM, "state": {"status": 0}}, "b")
    rid = _rule(r, "x", [{"address": f"/sensors/{a}/state/status", "operator": "eq", "value": "0"},
                         {"address": f"/sensors/{a}/state/lastupdated", "operator": "dx"},
                         {"address": f"/sensors/{b}/state/status", "operator": "eq", "value": "1"}], [])
    r.write("PUT", f"/sensors/{b}/state", {"status": 1})  # A unchanged: the rule is evaluated, dx is false
    assert rid not in _fired(r)
    r.write("PUT", f"/sensors/{a}/state", {"status": 0})  # control: A written (lastupdated changes)
    assert _fired(r) == [rid]


def test_hits_run_in_ascending_rule_id(rig: Rig) -> None:
    """canary `hit-order-reversed`: two rules on one trigger run lowest id first (the bridge's order)."""
    r = rig
    sw = _sensor(r, _SW, "sw")
    ids = [_rule(r, f"r{i}", [{"address": f"/sensors/{sw}/state/buttonevent", "operator": "eq", "value": "1002"},
                              {"address": f"/sensors/{sw}/state/lastupdated", "operator": "dx"}],
                 [{"address": "/groups/82/action", "method": "PUT", "body": {"on": True, "bri": 10 * (i + 1)}}])
           for i in range(3)]
    r.write("PUT", f"/sensors/{sw}/state", {"buttonevent": 1002})
    assert _fired(r) == ids
    assert r.e.res["lights"]["8"]["state"]["bri"] == 30  # last writer wins, as on the bridge


def test_bri_on_an_off_light_changes_nothing(rig: Rig) -> None:
    """canary `off-light-rule-removed`: v1 answers error 201 for bri/ct/xy without `on` on an off light."""
    r = rig
    assert r.e.res["lights"]["8"]["state"]["on"] is False
    sent = len(r.e.publisher.sent)
    r.write("PUT", "/lights/8/state", {"bri": 200})
    assert r.e.res["lights"]["8"]["state"]["bri"] != 200
    assert len(r.e.publisher.sent) == sent
    r.write("PUT", "/groups/82/action", {"bri": 200})  # a group action reaches the per-light rule itself
    assert r.e.res["lights"]["8"]["state"]["bri"] != 200
    assert len(r.e.publisher.sent) == sent
    r.write("PUT", "/lights/8/state", {"on": True, "bri": 200})  # control: with `on` it applies
    assert r.e.res["lights"]["8"]["state"]["bri"] == 200 and len(r.e.publisher.sent) == sent + 1


# ------------------------------------------------------------------ condition edge cases
def test_off_light_write_is_error_201_not_success(rig: Rig) -> None:
    """The refused write is reported as v1 error 201, and changes nothing."""
    r = rig
    out = r.write("PUT", "/lights/8/state", {"bri": 200})
    assert out[0]["error"]["type"] == 201 and out[0]["error"]["address"] == "/lights/8/state/bri", out
    assert r.e.res["lights"]["8"]["state"]["bri"] != 200


def test_not_in_window_is_the_negation(rig: Rig) -> None:
    """`not in` is true outside the window (rig clock: 12:00 local)."""
    c = {"address": "/config/localtime", "operator": "not in", "value": "T08:00:00/T09:00:00"}
    assert rig.e._cond(c, set(), False) is True
    assert rig.e._cond({**c, "operator": "in"}, set(), False) is False
    assert rig.e._cond({**c, "value": "T11:00:00/T13:00:00"}, set(), False) is False


def test_rule_with_non_object_action_is_refused(rig: Rig) -> None:
    """`actions: [1]` never reaches the store."""
    out = rig.write("POST", "/rules", {"name": "x", "conditions": [], "actions": [1]})
    assert out[0]["error"]["type"] == 7 and not rig.e.res["rules"]


def test_rule_with_unparseable_duration_is_refused(rig: Rig) -> None:
    """A malformed ddx/stable/in value is refused on create AND modify, never raised from tick()."""
    r = rig
    s = _sensor(r, {**_MEM, "state": {"status": 0}}, "s")
    bad = {"address": f"/sensors/{s}/state/lastupdated", "operator": "ddx", "value": "bad"}
    assert r.write("POST", "/rules", {"name": "x", "conditions": [bad], "actions": []})[0]["error"]["type"] == 7
    rid = _rule(r, "ok", [{**bad, "value": "PT00:00:05"}], [])
    out = r.write("PUT", f"/rules/{rid}", {"conditions": [bad]})
    assert out[0]["error"]["type"] == 7
    win = {"address": "/config/localtime", "operator": "in", "value": "garbage"}
    assert r.write("POST", "/rules", {"name": "w", "conditions": [win], "actions": []})[0]["error"]["type"] == 7
    r.write("PUT", f"/sensors/{s}/state", {"status": 1})
    r.settle(10)  # tick() runs the countdown without raising


def test_hue_sat_alert_reach_the_bulb(rig: Rig) -> None:
    """Accepted hue/sat/alert are published, not only mirrored."""
    r = rig
    r.write("PUT", "/lights/8/state", {"on": True})
    r.write("PUT", "/lights/8/state", {"hue": 10000, "sat": 200, "alert": "select"})
    topic, body = r.e.publisher.sent[-1]
    assert topic.endswith("/set") and body["color"] == {"hue": 54.93, "saturation": 78.74}, body
    assert body["effect"] == "blink"


def test_state_paths_actuate_only_on_put(rig: Rig) -> None:
    """POST/DELETE on a light or group state path is method-not-available, publishes nothing."""
    r = rig
    n = r.e.publisher.sent_total
    for m, path in (("DELETE", "/lights/8/state"), ("POST", "/lights/8/state"), ("POST", "/groups/82/action")):
        out = r.write(m, path, {"on": True})
        assert out[0]["error"]["type"] == 4, (m, path, out)
    assert r.e.publisher.sent_total == n and r.e.res["lights"]["8"]["state"]["on"] is False


# ------------------------------------------------------------------ action edge cases
def test_partial_hue_write_keeps_the_mirrors_saturation(rig: Rig) -> None:
    """A hue-only write publishes the saturation the bulb reported, never an invented 0."""
    r = rig
    r.write("PUT", "/lights/8/state", {"on": True, "hue": 10000, "sat": 200})
    assert r.e.res["lights"]["8"]["state"]["sat"] == 200
    r.write("PUT", "/lights/8/state", {"hue": 20000})
    _, body = r.e.publisher.sent[-1]
    assert body["color"]["saturation"] == 78.74, body


def test_partial_hue_write_without_a_mirrored_saturation_is_refused(rig: Rig) -> None:
    """The mirror has no sat (ct-mode bulb): a hue-only write is refused, nothing published."""
    r = rig
    r.write("PUT", "/lights/8/state", {"on": True})
    assert "sat" not in r.e.res["lights"]["8"]["state"]
    n = r.e.publisher.sent_total
    out = r.write("PUT", "/lights/8/state", {"hue": 20000})
    assert out[0]["error"]["type"] == 7 and out[0]["error"]["address"] == "/lights/8/state/sat", out
    assert r.e.publisher.sent_total == n and "hue" not in r.e.res["lights"]["8"]["state"]


def test_hs_report_fills_hue_and_sat() -> None:
    """Z2M colour in hs (native) or xy-with-hue reports reach the mirror as v1 hue/sat."""
    from hue_bridge_ui.engine.devices import state_from_z2m
    got = state_from_z2m({"color": {"hue": 54.93, "saturation": 78.74}, "color_mode": "hs"})
    assert got["hue"] == 10000 and got["sat"] == 200, got
    got = state_from_z2m({"color": {"x": 0.3, "y": 0.3, "hue": 54.93, "saturation": 78.74}, "color_mode": "xy"})
    assert got["hue"] == 10000 and got["sat"] == 200 and got["xy"] == [0.3, 0.3], got


# ------------------------------------------------------------------ more rule edge cases
def test_partial_hs_report_is_parsed_per_component() -> None:
    """Zigbee reports hue and saturation separately; each half is parsed on its own."""
    from hue_bridge_ui.engine.devices import state_from_z2m
    assert state_from_z2m({"color": {"hue": 120}}) == {"hue": 21845}
    assert state_from_z2m({"color": {"saturation": 50}}) == {"sat": 127}


def test_hue_only_report_updates_the_mirror_and_fires_a_change(rig: Rig) -> None:
    """Baseline hue 0 / sat 127, a hue-only report -> hue 21845, sat kept, a hue change event."""
    from tests.engine.fake_z2m import LIGHT8
    r = rig
    r.write("PUT", "/lights/8/state", {"on": True})
    r.settle(0.5)
    r.e._light_msg(r.e.devices[LIGHT8], {"color": {"hue": 0, "saturation": 50}}, False)  # baseline hue 0 / sat 127
    assert (r.e.res["lights"]["8"]["state"]["hue"], r.e.res["lights"]["8"]["state"]["sat"]) == (0, 127)
    before = dict(r.e.changed_at)
    r.settle(1)
    r.e._light_msg(r.e.devices[LIGHT8], {"color": {"hue": 120}}, False)
    st = r.e.res["lights"]["8"]["state"]
    assert st["hue"] == 21845 and st["sat"] == 127, st
    assert r.e.changed_at["lights/8/state/hue"] != before.get("lights/8/state/hue")  # a hue change event
    assert r.e.changed_at.get("lights/8/state/sat") == before.get("lights/8/state/sat")  # sat untouched


def test_non_string_alert_is_refused_at_the_door(rig: Rig) -> None:
    """`alert` as a JSON array/object is v1 error 7 before the mirror is touched."""
    r = rig
    r.write("PUT", "/lights/8/state", {"on": True})
    n, before = r.e.publisher.sent_total, r.e.res["lights"]["8"]["state"].get("alert")
    for bad in (["select"], {"a": 1}, "nonsense"):
        out = r.write("PUT", "/lights/8/state", {"alert": bad})
        assert out[0]["error"]["type"] == 7 and out[0]["error"]["address"] == "/lights/8/state/alert", (bad, out)
        out = r.write("PUT", "/groups/82/action", {"alert": bad})
        assert out[0]["error"]["type"] == 7, (bad, out)
    assert r.e.publisher.sent_total == n and r.e.res["lights"]["8"]["state"].get("alert") == before


def test_rule_with_non_string_alert_is_refused(rig: Rig) -> None:
    """The same check runs in `_validate_rule`."""
    act = {"address": "/lights/8/state", "method": "PUT", "body": {"alert": ["select"]}}
    out = rig.write("POST", "/rules", {"name": "x", "conditions": [], "actions": [act]})
    assert out[0]["error"]["type"] == 7 and not rig.e.res["rules"], out
