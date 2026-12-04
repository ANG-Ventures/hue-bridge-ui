"""Live cycle drill: a planted FOREIGN `all_on dx` rule closes a loop with
an automation of ours, and both compile and install refuse it with CYCLE.

Fenced: the foreign rule is created by the canary key (foreign to Hue Bridge UI), DISABLED (it never runs;
the cycle graph counts it because it can be enabled at any time), and its one action writes only a
throwaway canary CLIP sensor. Ours would write group 82 (light 8) but is never installed.
Runs offline (RuleBridge) and live (`--mode acceptance`, together with test_goldens.py so the
rig's session verdict still sees every golden).
"""

from __future__ import annotations

import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any

import pytest

from hue_bridge_ui.backend import CompileError, Reason
from hue_bridge_ui.model.automation import Automation, Behavior, SetGroup, VirtualValue
from tests.compiler.conftest import Rig
from tests.compiler.harness import GROUP


@contextmanager
def _planted_rule(rig: Rig, body: dict[str, Any]) -> Iterator[str]:
    """The foreign rule, removed on exit. Live: created AND deleted by the exempt canary planter
    (tests/harness/canary.py, `hue_bridge_ui#canary` key); this file sends no request itself."""
    # branch on the tier, not isinstance: pytest imports conftest under a second module name
    st: Any = rig.stage
    if rig.tier == "live":
        with st.planter.temporary("rules", body) as rid:
            yield str(rid)
        return
    assert rig.fb is not None
    rid = str(max(int(k) for k in rig.fb.dump["rules"]) + 1)
    rig.fb.dump["rules"][rid] = {**body, "owner": "canary-owner", "created": "2026-10-31T00:00:00",
                                 "lasttriggered": "none", "timestriggered": 0, "recycle": False}
    try:
        yield rid
    finally:
        rig.fb.dump["rules"].pop(rid, None)


def test_planted_foreign_all_on_rule_refuses_compile_and_install(crig: Rig) -> None:
    st, be, w = crig.stage, crig.backend, crig.w
    sid = st.plant("cyc", "CLIPGenericStatus")
    src = Automation("cyc", "Cycle drill", (Behavior(VirtualValue(sid, 1), (SetGroup(GROUP, on=False),)),))
    stale = be.compile(src, be.view(w.bridge_id))  # compiled BEFORE the foreign rule exists: accepted
    foreign = {"name": "hue_bridge_ui canary cyc", "status": "disabled",
               "conditions": [{"address": f"/groups/{GROUP}/state/all_on", "operator": "eq", "value": "false"},
                              {"address": f"/groups/{GROUP}/state/all_on", "operator": "dx"}],
               "actions": [{"address": f"/sensors/{sid}/state", "method": "PUT", "body": {"status": 1}}]}
    with _planted_rule(crig, foreign) as rid:
        before = sorted(w.reader.full()["rules"])
        t0 = time.monotonic()
        with pytest.raises(CompileError) as ce:
            be.compile(src, be.view(w.bridge_id))
        assert ce.value.reason is Reason.CYCLE and f"rules/{rid}" in ce.value.detail, ce.value
        with pytest.raises(CompileError) as ie:
            be.install(stale)
        assert ie.value.reason is Reason.CYCLE and f"rules/{rid}" in ie.value.detail, ie.value
        after = sorted(w.reader.full()["rules"])
        assert after == before, "install refused but something was written"
        assert not [r for r in w.store.all_rows() if '"auto:cyc"' in r[2]], "no receipt for the refused install"
        print(f"\nR3 CYCLE DRILL ({crig.tier}): foreign rules/{rid} (all_on dx, disabled, canary key); "
              f"compile -> {ce.value}; install of the plan compiled before the rule -> {ie.value}; "
              f"rules before == after ({len(before)}); {time.monotonic() - t0:.2f}s")
