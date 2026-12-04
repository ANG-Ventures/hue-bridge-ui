"""Read-only scratch-product effects route through the exact browser tunnel."""
from tests.e2e.probes_effects import Probe, probe  # noqa: F401
from tests.harness.effects_ui_gate import run_ui


def test_ui_preflight(probe: Probe) -> None:
    run_ui(probe, preflight=True)
