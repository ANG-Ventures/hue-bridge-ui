"""Wrap-midnight windows with a weekday mask (from a live run at 2026-11-01 00:03).

The bridge tests a `W<mask>` against the day the interval STARTED: 23:53-00:13 on {Sun,Tue} does not fire at
00:03 Sun, because that interval began on Saturday. One v1 condition cannot express "the masked days, in local
time, across midnight", so the compiler and the programmer form refuse it in words. The goldens rig refuses to
start the clock goldens (15-17) within 15 min of the bridge's midnight. Every case is checked on a fake clock at
23:55 and at 00:05."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace
from typing import Any

import pytest

from hue_bridge_ui.backend import CompileError, Reason
from hue_bridge_ui.backend.hue_v1_rules.compiler import compile_automation
from hue_bridge_ui.model.automation import SetGroup, TimeWindow
from hue_bridge_ui.web import programs as prog
from tests._fixtures import DEV_BRIDGE
from tests.compiler.conftest import offline_rule_bridge
from tests.compiler.harness import midnight_hazard, run_golden
from tests.compiler.test_refusals import one, view
from tests.fakebridge import synthetic_key

SAT_2355 = datetime(2026, 10, 31, 23, 55, 0)
SUN_0005 = datetime(2026, 11, 1, 0, 5, 0)
WRAP = "W{mask:03d}/T23:53:00/T00:13:00"


def _bits(*days: str) -> int:
    from hue_bridge_ui.model.automation import WEEKDAY_BITS
    return sum(WEEKDAY_BITS[d] for d in days)


def _sim_in(at: datetime, value: str) -> bool:
    rb = offline_rule_bridge(synthetic_key(), synthetic_key())
    rb.t0, rb.now = at, 0.0
    return rb._in(value)


def test_the_fake_clock_straddles_midnight() -> None:
    assert SAT_2355.strftime("%a") == "Sat" and SUN_0005.strftime("%a") == "Sun"


# ------------------------------------------------------------------ the bridge's semantic, in the rule sim
def test_sim_applies_the_mask_to_the_intervals_start_day() -> None:
    """The sim used to test the evaluation day, so it would have fired at 00:05 Sun and hidden the live miss."""
    sun_tue = WRAP.format(mask=_bits("sun", "tue"))
    assert _sim_in(SAT_2355, sun_tue) is False  # Saturday is not masked
    assert _sim_in(SUN_0005, sun_tue) is False  # the live miss: this interval started on Saturday
    sat = WRAP.format(mask=_bits("sat"))
    assert _sim_in(SAT_2355, sat) is True and _sim_in(SUN_0005, sat) is True  # the whole Saturday-night interval
    plain = "T23:53:00/T00:13:00"
    assert _sim_in(SAT_2355, plain) is True and _sim_in(SUN_0005, plain) is True
    # a window that does not wrap still tests the evaluation day
    assert _sim_in(SUN_0005, f"W{_bits('sun'):03d}/T00:00:00/T00:10:00") is True
    assert _sim_in(SUN_0005, f"W{_bits('sat'):03d}/T00:00:00/T00:10:00") is False


# ------------------------------------------------------------------ the compiler refuses it
def _win(start: str, end: str, *days: str) -> Any:
    from hue_bridge_ui.model.automation import Automation, Behavior, Button
    return Automation("t", "t", (Behavior(Button("24", 1), (SetGroup("82", on=True),),
                                          (TimeWindow(start, end, days),)),))


def test_compiler_refuses_a_weekday_mask_on_a_wrapping_window() -> None:
    with pytest.raises(CompileError) as e:
        compile_automation(_win("23:53:00", "00:13:00", "sun", "tue"), view())
    assert e.value.reason is Reason.UNSUPPORTED
    assert "past midnight" in e.value.detail and "day before" in e.value.detail and "sun,tue" in e.value.detail


@pytest.mark.parametrize("start,end,days", [("23:53:00", "00:13:00", ()),  # wraps, every day
                                            ("23:53:00", "00:13:00", ("mon", "tue", "wed", "thu", "fri", "sat",
                                                                      "sun")),  # wraps, all 7 = every day
                                            ("23:40:00", "23:59:59", ("sat",)),  # masked, no wrap
                                            ("00:00:00", "00:13:00", ("sun",))])
def test_the_safe_shapes_still_compile(start: str, end: str, days: tuple[str, ...]) -> None:
    plan = compile_automation(_win(start, end, *days), view())
    conds = [c for o in plan.rules for c in o.body["conditions"] if c["address"] == "/config/localtime"]
    assert len(conds) == 1 and conds[0]["value"].endswith(f"T{start}/T{end}")


def test_compiler_refusal_is_in_plain_words_via_the_generic_editor_reason() -> None:
    assert prog.reason_words("UNSUPPORTED") != prog.reason_words("NOT_A_CODE")


# ------------------------------------------------------------------ the programmer form says it first
def test_form_refuses_days_on_a_window_past_midnight() -> None:
    q = {"g": ["82"], "b1_short_release": ["off"], "ws": ["23:53"], "we": ["00:13"], "wd": ["sun", "tue"]}
    f = prog.form_from(q, [s.key for s in prog.slots("dimmer")])
    assert prog.switch_automation(DEV_BRIDGE, "60", "D", "60", None, prog.slots("dimmer"), f) is None
    assert any("past midnight" in e and "count as Saturday" in e for e in f.errors), f.errors
    ok = prog.form_from({k: v for k, v in q.items() if k != "wd"}, [s.key for s in prog.slots("dimmer")])
    assert prog.switch_automation(DEV_BRIDGE, "60", "D", "60", None, prog.slots("dimmer"), ok) is not None, ok.errors


def test_motion_form_refuses_it_too() -> None:
    f = prog.form_from({"g": ["82"], "m": ["on"], "ws": ["23:53"], "we": ["00:13"], "wd": ["sun"]}, [])
    assert prog.motion_automation(DEV_BRIDGE, "3", "S", "3", None, f) is None
    assert any("past midnight" in e for e in f.errors), f.errors


# ------------------------------------------------------------------ the goldens rig: clock hazard, fixture side
@pytest.mark.parametrize("at", [SAT_2355, SUN_0005, datetime(2026, 11, 1, 0, 14, 59),
                                datetime(2026, 10, 31, 23, 45, 1)])
@pytest.mark.parametrize("golden", ["15_window_wraps_midnight.json", "16_weekday_today.json",
                                    "17_weekday_excluded.json"])
def test_clock_goldens_refuse_near_midnight(golden: str, at: datetime) -> None:
    why = midnight_hazard(golden, at)
    assert why is not None and "refused" in why and at.strftime("%H:%M:%S") in why


@pytest.mark.parametrize("at", [datetime(2026, 11, 1, 0, 15, 1), datetime(2026, 10, 31, 23, 44, 59),
                                datetime(2026, 10, 31, 12, 0, 0)])
def test_clock_goldens_run_away_from_midnight(at: datetime) -> None:
    assert midnight_hazard("16_weekday_today.json", at) is None


@pytest.mark.parametrize("at", [SAT_2355, SUN_0005])
def test_other_goldens_ignore_the_clock(at: datetime) -> None:
    assert midnight_hazard("01_button_short_scene.json", at) is None


@pytest.mark.parametrize("at", [SAT_2355, SUN_0005])
def test_run_golden_refuses_before_any_write(at: datetime) -> None:
    """The refusal comes before `stage.begin()`: no stand-in, no scene, no install, no read beyond the clock."""
    calls: list[str] = []

    def touch(name: str) -> Any:
        def f(*a: Any, **k: Any) -> Any:
            calls.append(name)
            raise AssertionError(f"{name} called on a refused golden")
        return f

    stage = SimpleNamespace(w=SimpleNamespace(bridge_id=DEV_BRIDGE), now=lambda: at, begin=touch("begin"),
                            plant=touch("plant"), fire=touch("fire"), sleep=touch("sleep"), cleanup=touch("cleanup"),
                            bridge_id=DEV_BRIDGE)
    backend = SimpleNamespace(view=touch("view"), compile=touch("compile"), install=touch("install"))
    res = run_golden(stage, backend, {"_file": "16_weekday_today.json", "source": {}}, live=True)  # type: ignore[arg-type]
    assert res.error.startswith("refused:") and not res.ok and calls == []
