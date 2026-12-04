"""The compiler goldens (1-30, and 31 = the Hue Tap; shapes from the four behaviour reports).

    pytest tests/compiler/                       # offline: RuleBridge + recording proxy
    pytest tests/compiler/ --mode acceptance     # live on the dev bridge: every golden once

Each golden: compile the source against the bridge view -> the compiled rules/sensors must equal
the frozen `compiled` block -> install through BridgeWriter (proxy in the path) -> fire the
CLIP stand-in -> read back == `expect` -> uninstall. Offline also re-checks that uninstall left
the bridge exactly as before (rules + sensors, our resources gone).
"""

from __future__ import annotations

import json
from typing import Any

import pytest

from hue_bridge_ui.backend import CompiledPlan
from tests.compiler.conftest import Rig
from hue_bridge_ui.core.receipts import Receipt
from tests.compiler.harness import GOLDEN_COUNT, RESULTS, bundle_mismatch, load_goldens, run_golden, unresolve_plan

GOLDENS = load_goldens()


def test_all_goldens_present() -> None:
    assert len(GOLDENS) == GOLDEN_COUNT
    for g in GOLDENS:
        assert {"name", "shape", "mirrors", "source", "fire", "expect", "compiled"} <= set(g), g["_file"]


def _structure(rig: Rig) -> dict[str, Any]:
    full = rig.w.reader.full()
    out: dict[str, Any] = json.loads(json.dumps({"rules": {k: {f: v.get(f) for f in ("name", "status", "conditions", "actions")}
                                            for k, v in full["rules"].items()},
                                  "sensors": sorted(full["sensors"]),
                                  "resourcelinks": sorted(full.get("resourcelinks") or {})}))
    return out


def _clockless(compiled: Any) -> Any:
    """The frozen block resolves `$T()`/`$DAY()` at the offline clock (Sat 12:00). Live, the
    bridge clock differs, so only the `/config/localtime` VALUE is masked there; the window's
    effect is still asserted by the golden's `expect` (inside fires, outside does not)."""
    text = json.dumps(compiled)
    out = json.loads(text)
    for r in out.get("rules", []):
        for c in r["conditions"]:
            if c.get("address") == "/config/localtime":
                c["value"] = "<bridge-clock window>"
    return out


@pytest.mark.parametrize("g", GOLDENS, ids=[g["_file"].removesuffix(".json") for g in GOLDENS])
def test_golden(crig: Rig, g: dict[str, Any], request: pytest.FixtureRequest) -> None:
    live = crig.tier == "live"
    seen: list[dict[str, Any]] = []

    def on_compiled(plan: CompiledPlan, ids: dict[str, str]) -> None:
        seen.append(unresolve_plan(plan, ids))

    def on_installed(receipt: Receipt) -> None:  # the bundle: links == the receipt's created set
        bad = bundle_mismatch(crig.w, receipt)
        if bad is not None:
            raise AssertionError(bad)

    before = None if live else _structure(crig)
    res = run_golden(crig.stage, crig.backend, g, live=live, on_compiled=on_compiled, on_installed=on_installed)
    RESULTS.setdefault("goldens", []).append(res)
    assert not res.error, res.error
    assert seen, "never compiled"
    want, got = (_clockless(g["compiled"]), _clockless(seen[0])) if live else (g["compiled"], seen[0])
    assert got == want, f"compiled output drifted from the golden:\n{json.dumps(seen[0], indent=1)}"
    assert res.ok, res.mismatches
    if before is not None:
        after = _structure(crig)
        assert after["rules"] == before["rules"] and after["sensors"] == before["sensors"] and \
            after["resourcelinks"] == before["resourcelinks"], "uninstall left residue"
