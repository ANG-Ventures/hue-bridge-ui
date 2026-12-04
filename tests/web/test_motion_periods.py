"""Motion programmer: 1..3 periods, daylight, motion page.

    pytest tests/compiler tests/web/test_programmer.py tests/web/test_motion_periods.py -q
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Iterator
from pathlib import Path

import pytest

from hue_bridge_ui.model.automation import (Automation, Behavior, DaylightIs, FlagIs, Presence, RecallScene, SetFlag, SetGroup,
                                     TimeWindow, Virtual, from_json, to_json)
from hue_bridge_ui.web import programs as prog
from tests._fixtures import DEV_BRIDGE
from tests.web.test_web import Served, serve_offline

MOTION = "3"  # Middle "Laundry Room Sensor" (SML003; light level = 4)
DAYLIGHT = "1"  # Middle Daylight sensor


def _q(**kw: str) -> dict[str, list[str]]:
    return {k: [v] for k, v in kw.items()}


def _compile(q: dict[str, list[str]], daylight: str | None = DAYLIGHT) -> tuple[prog.Form, Automation | None]:
    f = prog.form_from(q, [])
    return f, prog.motion_automation(DEV_BRIDGE, MOTION, "Laundry Room Sensor", MOTION, "4", f, daylight)


THREE = _q(g="82", p1_ws="06:00", p1_we="12:00", p1_m="scene", p1_m_s="sA", p1_after="5",
           p2_ws="12:00", p2_we="22:00", p2_m="on", p2_m_p="60", p2_after="10", p2_then="dim",
           p3_ws="22:00", p3_we="06:00", p3_m="on", p3_m_p="10", p3_after="2")


def test_three_periods_compile_to_windowed_on_and_unwindowed_flag_gated_off() -> None:
    f, a = _compile(THREE)
    assert a is not None, f.errors
    assert a.virtuals == tuple(Virtual(f"p{k}", flag=True) for k in (1, 2, 3))
    ons = [p for p in a.programs if isinstance(p, Behavior) and p.trigger == Presence(MOTION, True)]
    offs = [p for p in a.programs if isinstance(p, Behavior) and isinstance(p.trigger, Presence)
            and not p.trigger.present]
    assert len(ons) == 3
    wins = [next(r for r in p.restrictions if isinstance(r, TimeWindow)) for p in ons]
    assert [(w.start, w.end) for w in wins] == [("06:00:00", "12:00:00"), ("12:00:00", "22:00:00"),
                                                 ("22:00:00", "06:00:00")]
    for k, on in enumerate(ons, 1):
        assert SetFlag(f"@p{k}", True) in on.actions
        assert all(SetFlag(f"@p{j}", False) in on.actions for j in (1, 2, 3) if j != k)
    assert ons[0].actions[0] == RecallScene("82", "sA") and ons[1].actions[0] == SetGroup("82", on=True, bri=152)
    # every no-motion step: no window, gated by exactly its period's flag; the final off clears it
    assert len(offs) == 4  # p1 off, p2 dim + off, p3 off
    for p in offs:
        assert not any(isinstance(r, TimeWindow) for r in p.restrictions)
        assert len(p.restrictions) == 1 and isinstance(p.restrictions[0], FlagIs)
    by_flag = {p.restrictions[0].sensor: p for p in offs if SetGroup("82", on=False) in p.actions}  # type: ignore[union-attr]
    assert set(by_flag) == {"@p1", "@p2", "@p3"}
    for k in (1, 2, 3):
        assert SetFlag(f"@p{k}", False) in by_flag[f"@p{k}"].actions
    assert by_flag["@p2"].trigger == Presence(MOTION, False, 630)  # dim at 600 s, off 30 s later
    assert from_json(json.loads(json.dumps(to_json(a)))) == a
    assert len(a.name) + len(" v_p1") <= 22  # the memory sensor's name fits HUMAN_NAME_MAX (golden found it)


def test_daylight_checkbox_emits_daylight_false() -> None:
    f, a = _compile({**THREE, "daylight": ["1"]})
    assert a is not None, f.errors
    ons = [p for p in a.programs if isinstance(p, Behavior) and p.trigger == Presence(MOTION, True)]
    assert all(DaylightIs(DAYLIGHT, False) in p.restrictions for p in ons)
    f1, a1 = _compile(_q(g="82", m="on", daylight="1"))
    assert a1 is not None and a1.programs[0].restrictions == (DaylightIs(DAYLIGHT, False),)
    f2, a2 = _compile(_q(g="82", m="on", daylight="1"), daylight=None)
    assert a2 is None and any("no daylight sensor" in e for e in f2.errors)


@pytest.mark.parametrize("q,want", [
    (_q(g="82", p1_ws="22:00", p1_we="02:00", p1_m="on", p2_ws="01:00", p2_we="07:00", p2_m="on"), "overlap"),
    (_q(g="82", p1_ws="08:00", p1_we="18:00", p1_m="on", p2_ws="17:00", p2_we="20:00", p2_m="on"), "overlap"),
    (_q(g="82", p1_ws="08:00", p1_we="18:00", p1_m="on", p2_m="on", p2_after="5"), "every period needs"),
    (_q(g="82", p1_m="on", p2_ws="08:00", p2_we="10:00", p2_m="on"), "every period needs"),
])
def test_bad_periods_are_form_errors_and_nothing_compiles(q: dict[str, list[str]], want: str) -> None:
    f, a = _compile(q)
    assert a is None and any(want in e for e in f.errors), f.errors


def test_touching_periods_do_not_overlap() -> None:
    f, a = _compile(_q(g="82", p1_ws="22:00", p1_we="06:00", p1_m="on", p2_ws="06:00", p2_we="22:00", p2_m="on"))
    assert a is not None, f.errors


def test_old_single_window_url_compiles_identically() -> None:
    old = _q(g="82", m="on", m_p="60", dark="1", only_off="1", after="5", then="dim", ws="22:00", we="06:00")
    new = _q(g="82", p1_m="on", p1_m_p="60", dark="1", only_off="1", p1_after="5", p1_then="dim", p1_ws="22:00",
             p1_we="06:00")
    _, a = _compile(old)
    _, b = _compile(new)
    assert a is not None and a == b


def test_layout_add_and_remove_renumber() -> None:
    f = prog.form_from(_q(g="82", m="on", ws="08:00", we="10:00"), [])
    prog.motion_layout(f, add=True)
    ps = prog.motion_periods(f)
    assert len(ps) == 2 and ps[0]["ws"] == "08:00" and ps[1]["m"] == "scene"
    assert "ws" not in f.vals and f.vals["p1_ws"] == "08:00"
    f.vals.update(p2_ws="12:00", p2_we="14:00")
    prog.motion_layout(f, add=True)
    prog.motion_layout(f, add=True)  # capped at 3
    assert len(prog.motion_periods(f)) == 3
    prog.motion_layout(f, rm=1)
    ps = prog.motion_periods(f)
    assert len(ps) == 2 and ps[0]["ws"] == "12:00"


def test_multi_period_program_hits_the_presence_conflict_check() -> None:
    """Via the switch pages' helper: every period's ON is a Presence trigger, so an enabled foreign rule on the
    sensor's presence entry is in the conflict set (the plan's tick, install's ack); a disabled one is not."""
    _, a = _compile(THREE)
    assert a is not None
    foreign = {"conditions": [{"address": f"/sensors/{MOTION}/state/presence", "operator": "eq", "value": "true"}],
               "actions": [], "status": "enabled"}
    assert prog.conflicts([("7", foreign), ("8", {**foreign, "status": "disabled"})], a) == ["7"]


def test_motion_now_groups_enabled_rules_by_window() -> None:
    def row(rid: str, win: str | None, ours: bool, status: str = "enabled") -> dict[str, object]:
        conds = [{"address": f"/sensors/{MOTION}/state/presence", "operator": "eq", "value": "true"}]
        if win:
            conds.append({"address": "/config/localtime", "operator": "in", "value": win})
        return {"id": rid, "status": status, "ours": ours, "body": {"conditions": conds, "actions": []}}
    rows = [row("1", "T07:00:00/T22:00:00", False), row("2", None, True), row("3", None, False, "disabled")]
    periods, both = prog.motion_now(rows, MOTION)
    assert [w for w, _ in periods] == ["all day", "between 07:00–22:00"]
    assert [r["id"] for r in periods[0][1]] == ["2"] and both


@pytest.fixture
def served(tmp_path: Path) -> Iterator[Served]:
    yield from serve_offline(tmp_path, poison=False)


def _text(h: str) -> str:
    return html.unescape(re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", h)))


def test_programmer_renders_periods_and_daylight(served: Served) -> None:
    r = served.get(f"/program/middle/{MOTION}?g=82&m=on&add=1")
    assert r.status_code == 200
    assert 'name="p2_ws"' in r.text and 'name="p1_m"' in r.text and 'name="daylight"' in r.text
    assert 'class="errs"' not in r.text  # adding a period is not a mistake
    t = _text(served.get(f"/program/middle/{MOTION}/plan?" + "&".join(
        f"{k}={v[0]}" for k, v in THREE.items() if not k.endswith("_s")).replace("p1_m=scene", "p1_m=on")).text)
    assert "06:00–12:00" in t and "22:00–06:00" in t


def test_motion_device_page(served: Served) -> None:
    r = served.get(f"/devices/middle/motion/{MOTION}")
    assert r.status_code == 200
    t = _text(r.text)
    assert "What it does now" in t and "Sensor settings" in t and "of 4" in t
    assert "the bridge's sunrise / sunset" in t
    assert "Change them in the Hue app for now." not in t and not re.search(r"\bC\d\b", t)  # no "not yet", no spec code
    assert "Sensitivity, 0 (least) to 4 (most)" in t  # the one setting Hue Bridge UI writes here
    # page order (lock 5): readings, what it does now, settings, device panel last
    i = [t.index(x) for x in ("motion now", "What it does now", "Sensor settings", "Bridge entries")]
    assert i == sorted(i)
