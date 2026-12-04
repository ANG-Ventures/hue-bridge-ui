from __future__ import annotations

import inspect

from hue_bridge_ui.core import volatility
from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.ownership import MappingView
from hue_bridge_ui.core.volatility import VOLATILE_V1, Role, ignored, self_mutated, volatile_fields


def test_entertainment_configuration_streaming_fields_are_volatile() -> None:
    cfg = Resource(Class.entertainment_configuration, "0d521b23-f55a-47cd-bf66-0de09f8318fb", {})
    for role in Role:
        f = volatile_fields(cfg, role)
        assert {"status", "active_streamer.*"} <= f and not ignored("light_services", f)


def test_table_is_keyed_cls_role_and_complete() -> None:
    assert set(VOLATILE_V1) == {(c, r) for c in Class for r in Role}
    for c in Class:
        base = VOLATILE_V1[(c, Role.revert_preflight)].base
        for r in Role:
            assert VOLATILE_V1[(c, r)].base == base  # roles add overlays, never remove


def test_recycle_appears_nowhere() -> None:
    src = inspect.getsource(volatility)
    assert "recycle" not in src.lower()
    for entry in VOLATILE_V1.values():
        assert not any("recycle" in f for f in entry.base | entry.overlay)


def test_foreign_diff_sensor_overlays() -> None:
    zll = Resource(Class.sensors, "65", {"type": "ZLLPresence"})
    assert "state.presence" in volatile_fields(zll, Role.foreign_diff)
    assert "state.presence" not in volatile_fields(zll, Role.revert_preflight)
    clip = Resource(Class.sensors, "9", {"type": "CLIPGenericStatus"})
    # not-ours CLIP status is compared unless the proxy recorded a foreign write this run
    assert "state.status" not in volatile_fields(clip, Role.foreign_diff)
    rec = [(Address(Class.sensors, "9", ("state",)), "state.status")]
    assert "state.status" in volatile_fields(clip, Role.foreign_diff, rec)
    assert "state.status" not in volatile_fields(clip, Role.revert_preflight, rec)
    day = Resource(Class.sensors, "1", {"type": "Daylight"})
    assert "state.daylight" in volatile_fields(day, Role.foreign_diff)


def test_recurring_schedule_starttime() -> None:
    once = Resource(Class.schedules, "1", {"localtime": "PT00:00:06"})
    rec = Resource(Class.schedules, "1", {"localtime": "W124/T06:00:00"})
    assert "starttime" not in volatile_fields(once, Role.foreign_diff)
    assert "starttime" in volatile_fields(rec, Role.foreign_diff)


def test_ignored_wildcards() -> None:
    assert ignored("state.on", {"state.*"})
    assert ignored("lastupdated", {"lastupdated"})
    assert not ignored("stateful", {"state.*"})


def test_self_mutated_from_refs() -> None:
    view = MappingView({
        (Class.groups, "3"): Resource(Class.groups, "3", {"lights": ["4", "5"]}),
        (Class.scenes, "AbCd1234"): Resource(Class.scenes, "AbCd1234", {"lights": ["6"]}),
    })
    rule = Resource(Class.rules, "7", {
        "conditions": [{"address": "/sensors/65/state/buttonevent", "operator": "eq", "value": "1002"}],
        "actions": [
            {"address": "/sensors/50/state", "method": "PUT", "body": {"status": 2}},
            {"address": "/groups/3/action", "method": "PUT", "body": {"scene": "AbCd1234"}},
            {"address": "/lights/8/state", "method": "PUT", "body": {"on": False}},
            {"address": "/scenes/ZzZz9999", "method": "PUT", "body": {"storelightstate": True}},
        ],
    })
    got = self_mutated([rule], view)
    L = Class.lights
    assert got == {
        (Address(Class.sensors, "50"), "state.status"),
        (Address(Class.groups, "3"), "action.*"),
        (Address(Class.groups, "3"), "state.*"),
        (Address(L, "4"), "state.*"), (Address(L, "5"), "state.*"),  # group members
        (Address(L, "6"), "state.*"),  # scene recall
        (Address(L, "8"), "state.on"),  # only the field the action writes
        (Address(Class.scenes, "ZzZz9999"), "lightstates.*"),
    }
    # the trigger sensor is not mutated by us
    assert not any(a == Address(Class.sensors, "65") for a, _ in got)


def test_self_mutated_sensor_config_on() -> None:
    # an "enable/disable our sensor" action (`PUT sensors/N/config {on}`,
    # compiled shape) mutates that sensor's `config.on`, AND its state: a disabled CLIP sensor
    # reports `state.flag`/`state.status` as null (measured on a bridge, 2026-10-31, live golden 28:
    # uninstall pre-flight refused on `state.flag` before this was in the overlay)
    rule = Resource(Class.rules, "9", {
        "conditions": [{"address": "/sensors/65/state/buttonevent", "operator": "eq", "value": "1002"}],
        "actions": [{"address": "/sensors/51/config", "method": "PUT", "body": {"on": False}}],
    })
    assert self_mutated([rule]) == {(Address(Class.sensors, "51"), "config.on"),
                                    (Address(Class.sensors, "51"), "state.status"),
                                    (Address(Class.sensors, "51"), "state.flag")}

