"""Motion period goldens: the compiled bodies of the motion
programmer's period forms, frozen under tests/compiler/c3_goldens/. Offline, against the Middle RuleBridge.

    pytest tests/compiler/test_motion_period_goldens.py -q
    HUE_BRIDGE_UI_C3_REGEN=1 pytest tests/compiler/test_motion_period_goldens.py -q   # rewrite after a deliberate change

Kept out of tests/compiler/goldens/ on purpose: those 31 are the live session's fire-and-readback set
(`GOLDEN_COUNT`, the coordinator's `goldens` row); these are compile-only.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.web import programs as prog
from tests._fixtures import DEV_BRIDGE
from tests.compiler.test_install import R, r  # noqa: F401  (the RuleBridge + writer fixture)

HERE = Path(__file__).parent / "c3_goldens"
MOTION, LIGHTLEVEL, DAYLIGHT = "3", "4", "1"  # Middle Laundry Room Sensor, its light level, the bridge Daylight

FORMS: dict[str, dict[str, str]] = {
    # two periods: a scene-less on by day, a dim night light that dims before it goes off
    "two_periods": {"g": "82", "p1_ws": "07:00", "p1_we": "22:00", "p1_m": "on", "p1_m_p": "80", "p1_after": "5",
                    "p2_ws": "22:00", "p2_we": "07:00", "p2_m": "on", "p2_m_p": "10", "p2_after": "2",
                    "p2_then": "dim", "dark": "1", "daylight": "1"},
    # the boundary case: motion at 21:59 in a period ending 22:00 still turns off: the off has no localtime
    "boundary_off_unwindowed": {"g": "82", "p1_ws": "07:00", "p1_we": "22:00", "p1_m": "on", "p1_after": "5",
                                "p2_ws": "23:00", "p2_we": "06:00", "p2_m": "on", "p2_m_p": "5", "p2_after": "1"},
}


def _compiled(rr: R, q: dict[str, str]) -> dict[str, Any]:
    from tests.web.test_programmer import _pc
    f = prog.form_from({k: [v] for k, v in q.items()}, [])
    a = prog.motion_automation(DEV_BRIDGE, MOTION, "Laundry Room Sensor", MOTION, LIGHTLEVEL, f, DAYLIGHT)
    assert a is not None, f.errors
    pc = _pc(rr)
    plan = pc.compile(a, pc.view(DEV_BRIDGE))
    return {"rules": [{k: o.body[k] for k in ("conditions", "actions")} for o in plan.rules],
            "sensors": [{k: o.body[k] for k in ("type", "state") if k in o.body} for o in plan.sensors]}


@pytest.mark.parametrize("name", list(FORMS))
def test_motion_period_golden(r: R, name: str) -> None:  # noqa: F811
    got = _compiled(r, FORMS[name])
    path = HERE / f"{name}.json"
    if os.environ.get("HUE_BRIDGE_UI_C3_REGEN") == "1":
        HERE.mkdir(exist_ok=True)
        path.write_text(json.dumps({"form": FORMS[name], "compiled": got}, indent=1) + "\n", encoding="utf-8")
    want = json.loads(path.read_text(encoding="utf-8"))
    assert want["form"] == FORMS[name]
    assert got == want["compiled"]


def test_boundary_off_rules_carry_no_localtime(r: R) -> None:  # noqa: F811
    got = _compiled(r, FORMS["boundary_off_unwindowed"])
    for rule in got["rules"]:
        addrs = {c["address"] for c in rule["conditions"]}
        on = any(c["address"].endswith("/presence") and c["value"] == "true" and c["operator"] == "eq"
                 for c in rule["conditions"])
        assert ("/config/localtime" in addrs) == on, rule  # windowed exactly when it is a motion-on rule


def test_old_single_window_url_compiles_identically(r: R) -> None:  # noqa: F811
    old = {"g": "82", "m": "on", "m_p": "60", "after": "5", "ws": "22:00", "we": "06:00"}
    new = {"g": "82", "p1_m": "on", "p1_m_p": "60", "p1_after": "5", "p1_ws": "22:00", "p1_we": "06:00"}
    assert _compiled(r, old) == _compiled(r, new)
