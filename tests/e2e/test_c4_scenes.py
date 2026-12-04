"""scenes-depth e2e: scenes depth on the dev bridge (Middle), through the recording proxy.

    test_12: create an ours scene -> try-it (ONE receipt) -> discard (light 8 reads back its pre-state) -> save ->
             delete (gone; its revert refused as non-revertible). Writes only light 8 and the scene it made.
    test_13: duplicate a foreign scene as ours -> edit the copy -> delete it; the foreign scene (body and
             stored light-states) is byte-equal before and after, and a delete of it is refused.

The module fixture reads every scene (with its light-states) and light 8 before and after: the bridge is
byte-equal afterwards on everything this file could write.

    pytest tests/e2e/test_c4_scenes.py                                              # offline tier (writable fake)
    pytest tests/e2e/test_c4_scenes.py --bridge EC5EEDFFFEAF55DC --mode acceptance --proxy   # via the coordinator
"""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.core.address import Class, Resource
from hue_bridge_ui.core.ownership import Ownership, OwnershipContext, classify
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.writer.errors import Code, WriteRefused
from hue_bridge_ui.writer.writer import light_signature
from tests.e2e.conftest import LiveRig

LIGHT = "8"
_CASES = frozenset({"try_discard_save_delete", "duplicate_as_mine"})


def _ctx(p2: LiveRig) -> OwnershipContext:
    return p2.w.ctx({})


def _mutations(p2: LiveRig) -> int:
    return len(p2.proxy.lines) if p2.proxy else 0


@pytest.fixture(scope="module", autouse=True)
def c4_evidence(p2: LiveRig) -> Any:
    from tests.e2e.rig import RESULTS
    from tests.harness.coordinator import save

    def snapshot() -> Any:
        scenes = {i: r.body for (c, i), r in p2.snapshot(lightstates=True).items() if c is Class.scenes}
        return json.loads(json.dumps({"scenes": scenes, "light": light_signature(p2.light(LIGHT))}, sort_keys=True))

    if p2.fb is not None:  # the offline fake stores no light-states for fixture scenes; a real bridge does
        for i, sc in p2.fb.dump["scenes"].items():
            p2.fb.lightstates.setdefault(i, {lid: {"on": True, "bri": 140, "ct": 366} for lid in sc.get("lights") or []})
    before = snapshot()
    evidence: dict[str, Any] = {"pid": os.getpid(), "tier": p2.tier, "passed": []}
    RESULTS["c4_scenes"] = evidence
    try:
        yield evidence
    finally:
        after = snapshot()
        evidence["restored"] = after == before
        if not evidence["restored"]:
            b, a = before["scenes"], after["scenes"]
            evidence["diff"] = sorted(i for i in {*b, *a} if b.get(i) != a.get(i)) \
                + (["light"] if before["light"] != after["light"] else [])
        evidence["unexplained"] = p2.proxy.unexplained() if p2.proxy else []
        save(p2.tmp / "c4-scenes-evidence.json", evidence)
        assert evidence["restored"], f"bridge differs from the pre-run read: {evidence.get('diff')}"


def test_12_scene_depth_try_discard_save_delete(p2: LiveRig, c4_evidence: dict[str, Any]) -> None:
    dc = DirectControl({p2.bridge_id: p2.w}, principal="ace")
    sc = dc.create_scene(p2.bridge_id, "Hue Bridge UI c4 e2e", [LIGHT], {LIGHT: {"on": True, "bri": 90, "ct": 300}})
    sid = sc.ops[0].addr.id
    before = light_signature(p2.light(LIGHT))
    tried = dc.try_lights(p2.bridge_id, {LIGHT: {"on": True, "bri": 41, "xy": [0.5, 0.41]}})
    assert [(o.addr.id, o.kind) for o in tried.ops] == [(LIGHT, OpKind.modify)] and tried.ops[0].pre_image
    assert p2.light(LIGHT)["bri"] == 41
    back = dc.revert(p2.bridge_id, tried.receipt_id)
    assert all(o.outcome.value == "ok" for o in back.ops), back
    assert light_signature(p2.light(LIGHT)) == before
    dc.edit_scene(p2.bridge_id, sid, name="ui c4 e2e saved",
                  lightstates={LIGHT: {"on": True, "bri": 41, "xy": [0.5, 0.41]}})
    gone = dc.delete_scene(p2.bridge_id, sid, confirm=f"delete /scenes/{sid}")
    assert (Class.scenes, sid) not in p2.snapshot()
    with pytest.raises(WriteRefused) as e:
        dc.revert(p2.bridge_id, gone.receipt_id)
    assert e.value.code is Code.NOT_REVERTIBLE
    c4_evidence["passed"].append("try_discard_save_delete")


def test_13_duplicate_foreign_scene_as_mine_foreign_byte_equal(p2: LiveRig, c4_evidence: dict[str, Any]) -> None:
    snap = p2.snapshot()
    ctx = _ctx(p2)
    foreign = [i for (c, i), r in sorted(snap.items()) if c is Class.scenes and r.body.get("owner")
               and classify(r, ctx).ownership is Ownership.foreign]
    def copyable(i: str) -> bool:  # every light carries a light-state the create can hold exactly
        ls = p2.w.reader.get_class(f"scenes/{i}").get("lightstates") or {}
        lights = snap[(Class.scenes, i)].body.get("lights") or []
        return bool(lights) and all(ls.get(lid) and set(ls[lid]) - {"hue", "sat"} <= {"on", "bri", "ct", "xy"}
                                    and ("xy" in ls[lid] or not {"hue", "sat"} & set(ls[lid])) for lid in lights)
    fid = next(i for i in foreign if copyable(i))
    pre = json.dumps(p2.w.reader.get_class(f"scenes/{fid}"), sort_keys=True)
    dc = DirectControl({p2.bridge_id: p2.w}, principal="ace")
    dup = dc.duplicate_scene(p2.bridge_id, fid, name="ui c4 dup")
    nid = dup.ops[0].addr.id
    assert nid != fid and classify(Resource(Class.scenes, nid, p2.w.reader.get_class(f"scenes/{nid}")),
                                   _ctx(p2)).ownership is Ownership.ours
    dc.edit_scene(p2.bridge_id, nid, name="ui c4 dup edited")
    dc.delete_scene(p2.bridge_id, nid, confirm=f"delete /scenes/{nid}")
    n = _mutations(p2)
    with pytest.raises(WriteRefused) as e:
        dc.delete_scene(p2.bridge_id, fid, confirm=f"delete /scenes/{fid}")
    assert e.value.code is Code.OWNERSHIP and e.value.reason == "foreign_delete", e.value
    assert _mutations(p2) == n, "a refused write reached the proxy"
    assert json.dumps(p2.w.reader.get_class(f"scenes/{fid}"), sort_keys=True) == pre
    c4_evidence["passed"].append("duplicate_as_mine")


TEST_NAMES = frozenset({"test_12_scene_depth_try_discard_save_delete",
                        "test_13_duplicate_foreign_scene_as_mine_foreign_byte_equal"})


def finish_c4_scenes(exitstatus: int) -> bool:
    """The `c4_scenes` coordinator row's completion record: written only on a clean live run."""
    from tests.e2e.rig import RESULTS
    from tests.harness.coordinator import save
    e = RESULTS.get("c4_scenes", {})
    passed = e.get("passed", [])
    ok = (exitstatus == 0 and set(passed) == _CASES and len(passed) == len(_CASES)
          and e.get("restored") is True and e.get("unexplained") == [])
    run, record = os.environ.get("HUE_BRIDGE_UI_COORDINATOR_RUN"), os.environ.get("HUE_BRIDGE_UI_RIG_COMPLETION_RECORD")
    if ok and e.get("tier") == "live" and run and record:
        save(Path(record), {"run": run, "tier": "live", "passed": len(passed), "restored": True,
                            "pid": e["pid"], "cases": sorted(passed)})
    return bool(ok)
