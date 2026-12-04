"""Goldens 32-38: the clock trigger forms F1..F5 and a clock trigger with a time-window
restriction. Each: compile against the Middle view -> the compiled sensors/rules/schedules equal the frozen
block -> install through BridgeWriter (proxy in the path) -> the sim clock runs to the due time -> light 8
reads back the golden state -> uninstall leaves rules/sensors/schedules exactly as before.

`HUE_BRIDGE_UI_FREEZE_GOLDENS=1` writes the compiled block of a golden whose block is null (never overwrites one).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.backend import CompiledPlan
from tests.compiler.harness import load_goldens, run_golden, unresolve_plan
from tests.schedules.conftest import SRig

ROOT = Path(__file__).parent / "goldens"
GOLDENS = load_goldens(ROOT)
CLOCK_GOLDEN_IDS = tuple(range(32, 39))


def test_goldens_32_to_38_present() -> None:
    assert [int(g["_file"][:2]) for g in GOLDENS] == list(CLOCK_GOLDEN_IDS)
    for g in GOLDENS:
        assert {"name", "shape", "mirrors", "source", "fire", "expect", "compiled"} <= set(g), g["_file"]


def _structure(r: SRig) -> dict[str, Any]:
    out: dict[str, Any] = json.loads(json.dumps({k: r.rb.dump[k] for k in ("rules", "sensors", "schedules")}))
    return out


@pytest.mark.parametrize("g", GOLDENS, ids=[g["_file"].removesuffix(".json") for g in GOLDENS])
def test_clock_golden(srig: SRig, g: dict[str, Any]) -> None:
    seen: list[dict[str, Any]] = []

    def on_compiled(plan: CompiledPlan, ids: dict[str, str]) -> None:
        seen.append(unresolve_plan(plan, ids))

    before = _structure(srig)
    res = run_golden(srig.stage, srig.backend, g, live=False, on_compiled=on_compiled)
    assert not res.error, res.error
    assert seen, "never compiled"
    if g["compiled"] is None and os.environ.get("HUE_BRIDGE_UI_FREEZE_GOLDENS") == "1":
        p = ROOT / g["_file"]
        d = json.loads(p.read_text())
        d["compiled"] = seen[0]
        p.write_text(json.dumps(d, indent=1) + "\n")
    else:
        assert seen[0] == g["compiled"], f"compiled output drifted from the golden:\n{json.dumps(seen[0], indent=1)}"
    assert res.ok, res.mismatches
    assert _structure(srig) == before, "uninstall left residue"
    assert not srig.proxy.unexplained()
