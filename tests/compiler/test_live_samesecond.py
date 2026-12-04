"""Two writes to a virtual inside ONE
bridge second. The premise: `lastupdated` has 1 s resolution, so the second write is no
`lastupdated dx` edge and the trigger drops it.

Measured on Middle (2026-10-31 20:26 PDT, canary-key probe, pid 9412, 6 trials, 5 of them with both
writes reading back the same `lastupdated` second): a rule `status eq 2 + lastupdated dx` fired on
EVERY second write, same second or not. The bridge raises the `lastupdated` edge per write, not per
change of its printed value. A same-value write fires `lastupdated dx` and not `status dx`.

This test is the guard: it installs a value trigger and drives `1` then `2` back to back, retrying
until the two writes read back the same `lastupdated` second, and requires the action to run. Offline
(RuleBridge, every CLIP write bumps the edge) and live (`--mode acceptance`, run together with
test_goldens.py so the rig's session verdict still sees every golden).
"""

from __future__ import annotations

from typing import Any

from hue_bridge_ui.model.automation import Automation, Behavior, SetGroup, VirtualValue
from tests.compiler.conftest import Rig
from tests.compiler.harness import GROUP, LIGHT, _light, _set_light


def test_second_write_inside_one_bridge_second_fires(crig: Rig) -> None:
    st, be, w = crig.stage, crig.backend, crig.w
    st.begin()
    sid = st.plant("ss", "CLIPGenericStatus")
    src = Automation("ss", "same second", (Behavior(VirtualValue(sid, 2), (SetGroup(GROUP, on=True, bri=77),)),))
    rec = be.install(be.compile(src, be.view(w.bridge_id)))
    seen: list[dict[str, Any]] = []
    try:
        for attempt in range(6):
            _set_light(w, {"on": False, "bri": 120})
            st.fire(sid, {"status": 0})
            st.sleep(1.3)
            st.fire(sid, {"status": 1})
            lu1 = w.reader.get_class(f"sensors/{sid}")["state"]["lastupdated"]
            st.fire(sid, {"status": 2})
            lu2 = w.reader.get_class(f"sensors/{sid}")["state"]["lastupdated"]
            st.sleep(1.5)
            light = _light(w)
            seen.append({"attempt": attempt, "lu1": lu1, "lu2": lu2, "on": light.get("on"), "bri": light.get("bri")})
            if lu1 == lu2:
                break
        print(f"\nSAME-SECOND ({crig.tier}): light {LIGHT} {seen}")
        same = [s for s in seen if s["lu1"] == s["lu2"]]
        assert same, f"no attempt landed both writes in one bridge second: {seen}"
        assert same[-1]["on"] is True and same[-1]["bri"] == 77, seen
    finally:
        be.uninstall(rec)
        st.cleanup()
