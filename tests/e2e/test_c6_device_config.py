"""device-config e2e: device_config on the dev bridge (Middle), through the recording proxy.

On the test light (lights/8): rename, read back, revert, read back the pre-image; the same for its
power-on behaviour (`config.startup.mode`). On the Mid Closet Dimmer (sensors/60, a ZLLSwitch): rename, the
only row a dimmer has (its `config.on` is off-table and stays refused); `config.on` must read true
before and after. On a motion sensor: `ledindication`, same cycle. The bridge
is byte-equal afterwards on every field this test wrote (each revert reads back the pre-image).

    pytest tests/e2e -k device_config                                              # offline tier (writable fake)
    pytest tests/e2e/test_c6_device_config.py --bridge EC5EEDFFFEAF55DC --mode acceptance --proxy
"""

from __future__ import annotations

import json
import os
import time
from typing import Any

import pytest

from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.core.receipts import Receipt
from hue_bridge_ui.writer.errors import WriteFailed
from tests.e2e.conftest import LiveRig

LIGHT = "8"
DIMMER = "60"  # Mid Closet Dimmer (ZLLSwitch, RWL022): the physical-sensor arm
_CASES = frozenset({"light_rename", "light_startup", "dimmer_rename", "motion_led"})
_CASE_OF = {"test_device_config_light_rename_readback_revert": "light_rename",
            "test_device_config_light_startup_readback_revert": "light_startup",
            "test_device_config_motion_led_readback_revert": "motion_led",
            "test_device_config_dimmer_rename_readback_revert": "dimmer_rename"}
STARTUP_SETTLE_S = 60.0


@pytest.fixture(scope="module", autouse=True)
def config_evidence(p2: LiveRig) -> Any:
    from tests.e2e.rig import RESULTS
    from hue_bridge_ui.writer.writer import bridge_read
    from tests.harness.coordinator import save

    def snapshot() -> Any:
        full = bridge_read(p2.w.reader.full)
        return {cls: {rid: {"name": b.get("name"),
                           "config": {k: v for k, v in b.get("config", {}).items()
                                      if k in {"startup", "on", "ledindication", "sensitivity", "tholddark", "tholdoffset", "devicemode"}}}
                      for rid, b in full[cls].items()} for cls in ("lights", "sensors")}

    before = snapshot()
    evidence: dict[str, Any] = {"pid": os.getpid(), "tier": p2.tier, "passed": [], "acks": []}
    RESULTS["device_config"] = evidence
    send = p2.w._session.send

    def capture(method: str, path: str, body: Any = None) -> Any:
        reply = send(method, path, body)
        evidence["acks"].append({"method": method, "path": path, "body": body, "reply": reply})
        return reply

    p2.w._session.send = capture  # type: ignore[method-assign]
    try:
        yield
    finally:
        p2.w._session.send = send  # type: ignore[method-assign]
        # After a startup write the bridge reports `configured: false` until the bulb confirms (~20 s);
        # byte equality is read once it settles, within a bound inside the run's 300 s (coordinator row).
        deadline = time.monotonic() + (STARTUP_SETTLE_S if p2.tier == "live" else 0)
        after = snapshot()
        while after != before and time.monotonic() < deadline:
            time.sleep(2)
            after = snapshot()
        evidence["restored"] = after == before
        evidence["unexplained"] = p2.proxy.unexplained() if p2.proxy else []
        save(p2.tmp / "device-config-evidence.json", evidence)
        assert evidence["restored"], "device settings/names differ from pre-image"


def finish_device_config(session: Any, exitstatus: int) -> bool:
    from tests.e2e.rig import RESULTS
    from pathlib import Path

    from tests.harness.coordinator import save
    e = RESULTS.get("device_config", {})
    passed = e.get("passed", [])
    picked = {_CASE_OF[i.name] for i in getattr(session, "items", []) if i.name in _CASE_OF}
    if picked != _CASES and e.get("tier") != "live":
        # an offline subset (-k, a node id, --lf) is graded on its own tests; acceptance needs every case
        return (exitstatus == 0 and set(passed) == picked and e.get("restored") is not False
                and not e.get("unexplained"))  # write accounting is never relaxed
    ok = (exitstatus == 0 and len(passed) == len(_CASES) and set(passed) == _CASES
          and e.get("restored") is True and e.get("unexplained") == [])
    run = os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN")
    record = os.environ.get("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD")  # the coordinator's `device_config` row names it
    if ok and e.get("tier") == "live" and run and record:
        save(Path(record),
             {"run": run, "tier": "live", "passed": len(passed), "restored": True,
              "pid": e["pid"], "cases": sorted(passed)})
    return bool(ok)


def _passed(case: str) -> None:
    from tests.e2e.rig import RESULTS
    RESULTS["device_config"]["passed"].append(case)


def _light(p2: LiveRig) -> dict[str, Any]:
    return dict(p2.w.reader.get_class(f"lights/{LIGHT}"))


def _proxy_ok(p2: LiveRig, n: int, path: str) -> None:
    """Every Hue Bridge UI PUT since `n` was permitted by the proxy's own check and settled: acknowledged (`ok`) or,
    for an ack shape validate_ack does not know yet, confirmed by the proxy's readback (`ok:readback`)."""
    if p2.proxy is None:
        return
    new = [ln for ln in p2.proxy.lines[n:] if ln.method == "PUT"]
    assert new and all(ln.addr == path and ln.permitted and ln.outcome in ("ok", "ok:readback") for ln in new), new
    assert p2.proxy.unexplained() == []


def _n(p2: LiveRig) -> int:
    return len(p2.proxy.lines) if p2.proxy else 0


def _cycle(p2: LiveRig, write: Any, read: Any, path: str) -> tuple[Any, Any, Receipt]:
    pre, n = read(), _n(p2)
    try:
        r = write()
    except WriteFailed as e:
        # the bridge may hold the write (its answer lost): the test puts it back now with an
        # ORDINARY revert, never left to the session finalizer's forced one. An op the writer could not verify
        # (`unknown`) is refused here by design; that refusal is chained and the finalizer stays the net
        p2.w.revert(e.receipt_id, principal="ace")
        raise
    reverted = False
    try:
        assert [o.outcome.value for o in r.ops] == ["ok"], r
        mid = read()
        p2.w.revert(r.receipt_id, principal="ace")
        reverted = True
    finally:
        if not reverted:
            # a failed readback/assertion after the write never leaves the device changed:
            # an ORDINARY revert, so a value another app set since is refused, never overwritten.
            # Its own failure never hides the original one: it is chained as the context
            p2.w.revert(r.receipt_id, principal="ace")
    _proxy_ok(p2, n, path)
    # a ZLL device applies a config change on its own schedule; the readback waits for the value (bounded)
    deadline = time.monotonic() + (STARTUP_SETTLE_S if p2.tier == "live" else 0)
    while read() != pre and time.monotonic() < deadline:
        time.sleep(2)
    assert read() == pre, (pre, read())
    return pre, mid, r


def test_device_config_light_rename_readback_revert(p2: LiveRig) -> None:
    dc = DirectControl({p2.bridge_id: p2.w}, principal="ace")
    pre, mid, r = _cycle(p2, lambda: dc.rename_light(p2.bridge_id, LIGHT, "closet name test"),
                         lambda: _light(p2)["name"], f"/lights/{LIGHT}")
    assert mid == "closet name test" and pre != mid
    assert r.ops[0].pre_image is not None and r.ops[0].pre_image["name"] == pre
    _passed("light_rename")


def test_device_config_light_startup_readback_revert(p2: LiveRig) -> None:
    dc = DirectControl({p2.bridge_id: p2.w}, principal="ace")
    before = _light(p2)["config"]["startup"]
    want = "safety" if before.get("mode") != "safety" else "powerfail"
    pre, mid, _ = _cycle(p2, lambda: dc.set_startup(p2.bridge_id, LIGHT, mode=want),
                         lambda: _light(p2)["config"]["startup"].get("mode"), f"/lights/{LIGHT}/config")
    assert mid == want and pre == before.get("mode")
    # `configured` is the bridge's (false until the bulb confirms); the written field is `mode` only.
    # Full startup equality, `configured` included, is the module's settled byte-equal check.
    after = _light(p2)["config"]["startup"]
    assert {k: v for k, v in after.items() if k != "configured"} == \
        {k: v for k, v in before.items() if k != "configured"}
    _passed("light_startup")


def test_device_config_motion_led_readback_revert(p2: LiveRig) -> None:
    dc = DirectControl({p2.bridge_id: p2.w}, principal="ace")
    full = p2.w.reader.full()
    sid = sorted((s for s, b in full["sensors"].items() if b.get("type") == "ZLLPresence"), key=int)[0]
    before = dict(full["sensors"][sid]["config"])
    pre, mid, _ = _cycle(p2, lambda: dc.set_motion_config(p2.bridge_id, sid, ledindication=not before["ledindication"]),
                         lambda: p2.w.reader.get_class(f"sensors/{sid}")["config"]["ledindication"],
                         f"/sensors/{sid}/config")
    assert mid is (not before["ledindication"]) and pre is before["ledindication"]
    after = p2.w.reader.get_class(f"sensors/{sid}")["config"]
    keep = ("on", "sensitivity", "ledindication")
    assert {k: after[k] for k in keep} == {k: before[k] for k in keep}
    _passed("motion_led")


def test_device_config_dimmer_rename_readback_revert(p2: LiveRig) -> None:
    """The physical-sensor arm on sensors/60. gives a ZLLSwitch only `name` (and
    `devicemode` on a wall module), so the cycle is a rename; the dimmer must stay enabled throughout."""
    dc = DirectControl({p2.bridge_id: p2.w}, principal="ace")

    def sensor() -> dict[str, Any]:
        return dict(p2.w.reader.get_class(f"sensors/{DIMMER}"))

    before = sensor()
    assert before["type"] == "ZLLSwitch" and before["config"]["on"] is True, before
    pre, mid, r = _cycle(p2, lambda: dc.rename_sensor(p2.bridge_id, DIMMER, "dimmer name test"),
                         lambda: sensor()["name"], f"/sensors/{DIMMER}")
    assert mid == "dimmer name test" and pre == before["name"]
    assert r.ops[0].pre_image is not None and r.ops[0].pre_image["name"] == pre
    assert sensor()["config"]["on"] is True  # the revert left the dimmer enabled
    _passed("dimmer_rename")
