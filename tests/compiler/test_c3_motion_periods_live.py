"""Motion periods e2e: a 2-period motion program on a
Hue Bridge UI-planted CLIPPresence decoy (never a foreign motion rule), group 82 = light 8.

Period 1 holds the bridge's current minute and ends within 2 min; period 2 is hours away. Motion inside period 1
turns light 8 on; the bridge clock then passes the period's end; no-motion for 1 min still turns it off (the off is
flag-gated, never windowed); motion again, now outside both periods, leaves it off (the negative control).
Uninstall leaves rules + sensors byte-equal to before (the decoy is the rig's own, swept on exit).

    pytest tests/compiler/test_c3_motion_periods_live.py -q                                     # offline (RuleBridge)
    pytest tests/compiler/test_c3_motion_periods_live.py --mode acceptance --proxy --bridge EC5EEDFFFEAF55DC
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta
from typing import Any

from hue_bridge_ui.model.automation import FlagIs, TimeWindow
from hue_bridge_ui.web import programs as prog
from tests.compiler.conftest import Rig
from tests.compiler.harness import GROUP, RESULTS, _light, _set_light

_VOLATILE = ("lasttriggered", "timestriggered", "state")


def _snap(full: dict[str, Any], skip: set[str]) -> str:
    return json.dumps({c: {i: {k: v for k, v in b.items() if k not in _VOLATILE}
                           for i, b in (full.get(c) or {}).items() if not (c == "sensors" and i in skip)}
                       for c in ("rules", "sensors")}, sort_keys=True)


def _wait_light(crig: Rig, want_on: bool, budget_s: float) -> float:
    """Poll light 8 until `on == want_on`; seconds waited, or -1 on the budget."""
    t = 0.0
    while t <= budget_s:
        if _light(crig.w).get("on") is want_on:
            return t
        crig.stage.sleep(2.0)
        t += 2.0
    return -1.0


def _hhmm(t: datetime) -> str:
    return t.strftime("%H:%M")


def test_motion_periods_off_follows_the_light_past_the_window(crig: Rig) -> None:
    pir = crig.stage.plant("pir", "CLIPPresence")
    crig.stage.fire(pir, {"presence": False})
    pre = crig.w.reader.full()
    before = _snap(pre, {pir})
    now = crig.stage.now()
    end = (now + timedelta(minutes=2)).replace(second=0)
    q = {"g": GROUP, "p1_ws": _hhmm(now - timedelta(minutes=1)), "p1_we": _hhmm(end), "p1_m": "on", "p1_m_p": "60",
         "p1_after": "1", "p2_ws": _hhmm(now + timedelta(hours=3)), "p2_we": _hhmm(now + timedelta(hours=5)),
         "p2_m": "on", "p2_m_p": "10", "p2_after": "1"}
    f = prog.form_from({k: [v] for k, v in q.items()}, [])
    src = prog.motion_automation(crig.w.bridge_id, pir, "Motion decoy", pir, None, f)
    assert src is not None, f.errors
    ons = [p for p in src.programs if any(isinstance(r, TimeWindow) for r in p.restrictions)]
    assert len(ons) == 2 and all(any(isinstance(r, FlagIs) for r in p.restrictions)
                                 for p in src.programs if p not in ons)
    plan = crig.backend.compile(src, crig.backend.view(crig.w.bridge_id))  # the rig's backend: proxy + receipts
    _set_light(crig.w, {"on": False, "transitiontime": 0})
    rec = crig.backend.install(plan)
    try:
        crig.stage.fire(pir, {"presence": True})
        t_on = _wait_light(crig, True, 20)
        assert t_on >= 0, "motion inside period 1 did not turn light 8 on"
        # let the bridge clock leave period 1 before the no-motion timer starts
        while crig.stage.now() < end + timedelta(seconds=5):
            crig.stage.sleep(5.0)
        crig.stage.fire(pir, {"presence": False})
        t_off = _wait_light(crig, False, 90)
        assert t_off >= 0, "the off did not follow the light past the end of its period"
        crig.stage.fire(pir, {"presence": True})  # outside both periods: nothing turns on
        crig.stage.sleep(8.0)
        assert _light(crig.w).get("on") is False, "motion outside every period turned light 8 on"
        crig.stage.fire(pir, {"presence": False})
    finally:
        un = crig.backend.uninstall(rec)
        left = crig.stage.cleanup()  # the decoy goes now, as run_golden does: the offline rig is session-wide
    assert left == [], f"decoy not removed: {left}"
    after = crig.w.reader.full()
    assert pir not in after["sensors"], "the decoy is still on the bridge"
    assert _snap(after, {pir}) == before, "uninstall left residue or touched a foreign resource"
    RESULTS["c3"] = {"passed": True, "receipt": rec.receipt_id, "on_s": t_on, "off_after_window_s": t_off,
                     "period1": f"{q['p1_ws']}-{q['p1_we']}", "at": time.strftime("%Y-%m-%dT%H:%M:%S")}
    print(f"\nC3 MOTION PERIODS ({crig.tier}): decoy {pir}; on {t_on:.0f}s after motion in {q['p1_ws']}-{q['p1_we']}; "
          f"off {t_off:.0f}s after no-motion past the window end; motion outside both periods -> stays off; "
          f"receipt {rec.receipt_id} uninstalled {un.receipt_id}; rules+sensors byte-equal "
          f"({len(after['rules'])} rules, {len(after['sensors'])} sensors)")


def test_coordinator_row_admits_exactly_this_file() -> None:
    """The coordinator's `c3_motion_periods` row: this file alone (with the live flags) starts it; mixed refuses."""
    import pytest

    from tests.harness import coordinator as co

    me = "tests/compiler/test_c3_motion_periods_live.py"
    row = co.validate_selection([me, "-q", "-s", "--proxy", "--mode=acceptance", f"--bridge={co.BRIDGE}"])
    assert row.name == "c3_motion_periods" and row.recovery_kind == "compiler" and row.bound_s
    assert row.require == {"tier": "live", "selection": "c3_motion_periods", "passed": True, "restored": True}
    for bad in ([me, "tests/compiler/test_goldens.py"], [me, "tests/compiler/test_c2_switch_conflict.py"], [me, me]):
        with pytest.raises(co.CoordinatorRefused):
            co.validate_selection(bad)
