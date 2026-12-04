"""light-depth e2e: on the dev bridge's test light (lights/8), set a white
temperature, read it back, Undo (the receipt revert) and read back the pre-state; blink once and
check the bridge acknowledged `/lights/8/state/alert` (the readback alone cannot tell a blink from
nothing).

    pytest tests/e2e -k identify                                    # offline tier (writable fake)
    scripts/rig_coordinator.py start <uuid> --web-key .. --canary-key .. -- \\
        tests/e2e/test_c1_light.py --bridge=EC5EEDFFFEAF55DC --mode=acceptance --proxy   # live (`c1_light` row)

On the live tier the coordinator's `c1_light` row is clean only on the record `finish_c1` writes: this
test passed, the proxy saw exactly its three PUTs, all acknowledged and none unexplained, and the bridge
read after the Undo equals the read before (light 8 whole: name, config, state signature; the id set of
every class; nothing tagged).
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.core.tag import tag_of
from hue_bridge_ui.writer.errors import Code, WriteRefused
from hue_bridge_ui.writer.writer import light_signature
from tests.e2e.conftest import LiveRig
from tests.e2e.rig import RESULTS

LIGHT = "8"


def bridge_state(p2: LiveRig) -> dict[str, Any]:
    """What light-depth must leave exactly as it found it: light 8 (name, config, state signature), every class's
    id set (nothing created or deleted), and the resources carrying our tag (none)."""
    snap = p2.snapshot()
    body = dict(p2.w.reader.get_class(f"lights/{LIGHT}"))
    light = {"name": body.get("name"), "config": body.get("config"), "state": light_signature(body["state"])}
    ids: dict[str, list[str]] = {}
    for (c, i) in snap:
        ids.setdefault(c.value, []).append(i)
    return {"light8": light, "ids": {k: sorted(v) for k, v in sorted(ids.items())},
            "tagged": sorted(f"/{c.value}/{i}" for (c, i), r in snap.items() if tag_of(r) is not None)}


def test_c1_identify_and_ct_set_readback_undo(p2: LiveRig) -> None:
    dc = DirectControl({p2.bridge_id: p2.w}, principal="ace")
    before = bridge_state(p2)
    pre = light_signature(p2.light(LIGHT))
    n0 = len(p2.proxy.lines) if p2.proxy else 0
    set_ct = dc.set_light(p2.bridge_id, LIGHT, on=True, ct=452, transitiontime=0)
    assert [o.outcome.value for o in set_ct.ops] == ["ok"], set_ct
    assert p2.light(LIGHT)["ct"] == 452 and p2.light(LIGHT)["colormode"] == "ct"

    n = len(p2.proxy.lines) if p2.proxy else len(p2.fb.writes) if p2.fb else 0
    blink = dc.identify(p2.bridge_id, LIGHT)
    # `ok` is the writer's own verdict: only the bridge's `/lights/8/state/alert` success entry makes it
    # `ok` (`ack_only`); without one the op is `unknown`
    assert [(o.addr.cls.value, o.addr.id, o.kind.value, o.outcome.value) for o in blink.ops] == \
        [("lights", LIGHT, "modify", "ok")], blink
    if p2.proxy is not None:
        # the proxy settles a mutation "ok" only after `validate_ack` saw a success entry for every
        # field the PUT asked for: here `/lights/8/state/alert`
        new = [ln for ln in p2.proxy.lines[n:] if ln.method == "PUT"]
        assert [(ln.addr, ln.status, ln.outcome) for ln in new] == [(f"/lights/{LIGHT}/state", 200, "ok")], new
    elif p2.fb is not None:
        assert p2.fb.writes[n:] and p2.fb.writes[n][1:3] == (f"/lights/{LIGHT}/state", {"alert": "select"})

    # a blink writes no restorable field: its Undo is refused and never touches on/off
    with pytest.raises(WriteRefused) as e:
        p2.w.revert(blink.receipt_id, principal="ace")
    assert e.value.reason == "nothing_to_revert"
    assert p2.light(LIGHT)["on"] is True
    p2.w.revert(set_ct.receipt_id, principal="ace")  # Undo of the ct set
    assert light_signature(p2.light(LIGHT)) == pre

    after = bridge_state(p2)
    RESULTS["c1"] = {"before": before, "after": after, "blink": blink.receipt_id}
    assert after == before
    if p2.proxy is not None:
        puts = [ln.as_json() for ln in p2.proxy.lines[n0:]]
        RESULTS["c1"]["puts"] = puts
        assert [(x["method"], x["addr"], x["outcome"]) for x in puts] == \
            [("PUT", f"/lights/{LIGHT}/state", "ok")] * 3, puts  # ct set, blink, Undo: nothing else
        assert p2.proxy.unexplained() == []
    RESULTS["c1"]["passed"] = True


def finish_c1(session: Any, exitstatus: int) -> bool:
    """The live `c1_light` grade (the e2e conftest's session hook calls this INSTEAD of the writer proxy gate,
    which needs canaries this test does not plant). Writes the coordinator's completion record only when
    green: the test passed, the run's exit path had nothing to revert, the tier is live."""
    c1 = RESULTS.get("c1") or {}
    # the exit path force-reverts every unreverted receipt. Exactly ONE refusal is expected: THIS test's blink
    # (`skip <its receipt id> direct:identify:8: ...:nothing_to_revert`, it wrote no restorable field). Any
    # other entry, a refusal of another receipt included, means the bridge was left dirty
    blink = c1.get("blink")
    expected = {f"skip {blink} direct:identify:{LIGHT}: {Code.SHAPE}:nothing_to_revert"} if blink else set()
    leftovers = [x for x in RESULTS.get("cleanup", []) if str(x) not in expected]
    green = exitstatus == 0 and c1.get("passed") is True and c1.get("before") == c1.get("after") and not leftovers
    record = os.environ.get("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD")
    if green and record and RESULTS.get("tier") == "live":
        path = Path(record)
        path.write_text(json.dumps({"run": os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN"), "tier": "live",
                                    "selection": "c1_light", "passed": True, "restored": True,
                                    "puts": len(c1.get("puts", [])), "light8": c1.get("after", {}).get("light8")}))
        os.chmod(path, 0o600)
    return green
