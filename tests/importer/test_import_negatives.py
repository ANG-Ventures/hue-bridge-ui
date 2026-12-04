"""Import negatives and the one-plan reserve exception.

Adopt binding: an adopt op with no import record, a record not `diffed`, a target outside the cluster, a
changed fingerprint, the wrong principal, a bridge outside `HUE_BRIDGE_UI_IMPORT_BRIDGES` -> refused, nothing written.
An adopted resource takes `status` only. Unsupported construct -> `IMPORT_UNSUPPORTED`, capacity short ->
`CAPACITY` with slots-to-free, nothing written. The reserve exception: the lowered reserve on Back holds for exactly the one
import plan whose record carries the grant, never on another bridge, never twice.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.importer import flow
from hue_bridge_ui.importer.cluster import ImportCapacity
from hue_bridge_ui.importer.decompile import ImportUnsupported
from hue_bridge_ui.writer.allowlist import Allowlist
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import Code, WriteRefused
from hue_bridge_ui.writer.writer import BridgeWriter, Op, Plan, reserve_exceptions
from tests.compiler.rulesim import RuleBridge
from tests.conftest import raw_dump
from tests.fakebridge import FakeBridge, make_pki, serve, synthetic_key
from tests.importer.conftest import MID_CLOSET, IRig, import_rig_bridge

BACK = "EC5EEDFFFE1D90AC"
BACK_NIGHTSTAND = "58140"  # Back "Jody’s Room Dimmer Nightstand": 18 rules -> 3 compiled once closed (below)
# No Back cluster is closed on the live baseline (test_importer.EXPECTED: every dimmer refuses `shared_memory`,
# the rest owner/trigger/empty), so the reserve exception has no live subject there (decided 2026-11-03). These reserve-exception
# tests are fakebridge-only: the Back dump minus the rules outside the Nightstand bundle that read its memory
# /sensors/53 (the iConnectHue "XFDani" animation 45-53 and the Wall dimmer's disabled /rules/69).
_NIGHTSTAND_MEMORY_READERS = frozenset({"45", "46", "47", "48", "49", "50", "51", "52", "53", "69"})


def _structure(rb: RuleBridge) -> str:
    return json.dumps({k: rb.dump[k] for k in ("rules", "sensors", "scenes", "resourcelinks")}, sort_keys=True)


def _refused(fn: Any, reason: str) -> WriteRefused:
    with pytest.raises(WriteRefused) as e:
        fn()
    assert e.value.reason == reason, (e.value.reason, e.value.detail)
    return e.value


# ------------------------------------------------------------------ adopt binding
def test_adopt_with_no_import_record_refused(irig: IRig) -> None:
    before = _structure(irig.rb)
    plan = Plan(DEV_BRIDGE, "x", (Op(OpKind.adopt, Address(Class.rules, "110"), {"status": "disabled"},
                                     import_id="im_nosuch"),))
    _refused(lambda: irig.w.execute(plan, principal="ace"), "adopt_no_import_record")
    assert _structure(irig.rb) == before


def test_adopt_outside_the_cluster_refused(irig: IRig) -> None:
    iid, _ = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    before = _structure(irig.rb)
    other = next(r for r in irig.rb.dump["rules"] if f"/rules/{r}" not in
                 irig.rb.dump["resourcelinks"][MID_CLOSET]["links"])
    plan = Plan(DEV_BRIDGE, "x", (Op(OpKind.adopt, Address(Class.rules, other), import_id=iid),))
    _refused(lambda: irig.w.execute(plan, principal="ace"), "adopt_not_in_cluster")
    assert _structure(irig.rb) == before


def test_adopt_with_a_changed_fingerprint_refused(irig: IRig) -> None:
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    irig.rb.dump["rules"][rid]["name"] = "renamed by iConnectHue"
    before = _structure(irig.rb)
    plan = Plan(DEV_BRIDGE, "x", (Op(OpKind.adopt, Address(Class.rules, rid), import_id=iid),))
    _refused(lambda: irig.w.execute(plan, principal="ace"), "adopt_fingerprint")
    assert _structure(irig.rb) == before


def test_adopt_by_apollo_refused(irig: IRig) -> None:
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    before = _structure(irig.rb)
    plan = Plan(DEV_BRIDGE, "x", (Op(OpKind.adopt, Address(Class.rules, p.enabled[0]), import_id=iid),))
    _refused(lambda: irig.w.execute(plan, principal="apollo"), "adopt_principal")
    _refused(lambda: flow.start_trial(irig.be, DEV_BRIDGE, iid, principal="apollo"), "adopt_principal")
    as_apollo = HueV1RulesBackend({DEV_BRIDGE: irig.w}, principal="apollo")  # the install's own principal
    _refused(lambda: flow.start_trial(as_apollo, DEV_BRIDGE, iid), "adopt_principal")
    assert _structure(irig.rb) == before


def test_adopt_outside_the_import_fence_refused(irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    before = _structure(irig.rb)
    monkeypatch.setenv("HUE_BRIDGE_UI_IMPORT_BRIDGES", "")  # kill switch: no adopts anywhere
    _refused(lambda: flow.start_trial(irig.be, DEV_BRIDGE, iid), "bridge_not_importable")
    monkeypatch.setenv("HUE_BRIDGE_UI_IMPORT_BRIDGES", "not-a-bridge")
    _refused(lambda: flow.start_trial(irig.be, DEV_BRIDGE, iid), "import_fence_malformed")
    assert _structure(irig.rb) == before


def test_adopt_once_the_record_left_diffed_refused(irig: IRig) -> None:
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    before = _structure(irig.rb)
    plan = Plan(DEV_BRIDGE, "x", (Op(OpKind.adopt, Address(Class.scenes, p.read.cluster.scenes[0]), import_id=iid),))
    _refused(lambda: irig.w.execute(plan, principal="ace"), "adopt_import_not_diffed")
    _refused(lambda: flow.start_trial(irig.be, DEV_BRIDGE, iid), "import_not_diffed")
    assert _structure(irig.rb) == before
    flow.restore(irig.be, DEV_BRIDGE, iid)


# ------------------------------------------------------------------ adopted = status only
def test_adopted_rule_takes_status_only(irig: IRig) -> None:
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    rid = p.enabled[0]
    before = _structure(irig.rb)
    bodies: list[dict[str, Any]] = [{"name": "mine now"}, {"status": "disabled", "name": "x"}, {"actions": []}]
    for body in bodies:
        plan = Plan(DEV_BRIDGE, "x", (Op(OpKind.modify, Address(Class.rules, rid), body, expect_tag=None),))
        with pytest.raises(WriteRefused) as e:
            irig.w.execute(plan, principal="ace")
        assert e.value.code is Code.OWNERSHIP, e.value
    plan = Plan(DEV_BRIDGE, "x", (Op(OpKind.delete, Address(Class.rules, rid), expect_tag=None),))
    with pytest.raises(WriteRefused) as e:
        irig.w.execute(plan, principal="ace", confirm=f"delete /rules/{rid}")
    assert e.value.code in (Code.OWNERSHIP, Code.CONFIRM), e.value
    assert _structure(irig.rb) == before
    flow.restore(irig.be, DEV_BRIDGE, iid)


# ------------------------------------------------------------------ unsupported / capacity: nothing written
def test_unsupported_construct_writes_nothing(irig: IRig) -> None:
    before = _structure(irig.rb)
    rid = "104"  # Mid Closet "XFDDimmer60Btn2000", enabled (a disabled original is not decompiled)
    assert irig.rb.dump["rules"][rid]["status"] == "enabled"
    irig.rb.dump["rules"][rid]["actions"].append({"address": "/schedules/1", "method": "PUT", "body": {"status": "enabled"}})
    with pytest.raises(ImportUnsupported) as e:
        flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    assert e.value.construct == "action:schedule", e.value.construct
    irig.rb.dump["rules"][rid]["actions"].pop()
    assert _structure(irig.rb) == before
    assert irig.w.store.adopted_rows() == []


def test_capacity_short_writes_nothing(tmp_path: Path, pki_dir: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUE_BRIDGE_UI_IMPORT_BRIDGES", DEV_BRIDGE)
    ours, foreign = synthetic_key(), synthetic_key()
    rb = import_rig_bridge(ours, foreign, free_rules=6)  # Mid Closet compiles to 4: 6 - 5 = 1 usable
    before = _structure(rb)
    with _writer(rb, ours, tmp_path, pki_dir, DEV_BRIDGE) as (w, be):
        with pytest.raises(ImportCapacity) as e:
            flow.propose_import(be, DEV_BRIDGE, MID_CLOSET)
        assert e.value.slots_to_free == 3 and "free 3 more" in str(e.value)
        assert w.store.adopted_rows() == []
    assert _structure(rb) == before


# ------------------------------------------------------------------ one-plan reserve exception on Back
def _writer(rb: RuleBridge, ours: str, tmp: Path, pki: Any, bid: str) -> Any:
    from contextlib import contextmanager

    @contextmanager
    def cm() -> Iterator[tuple[BridgeWriter, HueV1RulesBackend]]:
        kf = tmp / f"web-{bid}.key"
        kf.write_text(ours + "\n")
        with serve(rb, pki.leaf_cert, pki.leaf_key) as port:
            w = BridgeWriter.open("127.0.0.1", bid, kf, journal=tmp / bid / "j.jsonl", db=tmp / f"{bid}.db",
                                  allowlist=Allowlist(frozenset({bid}), frozenset()), ca_path=pki.ca, port=port)
            try:
                yield w, HueV1RulesBackend({bid: w})
            finally:
                w.close()
    return cm()


def _back_bridge(ours: str, foreign: str, free_rules: int) -> RuleBridge:
    rb = import_rig_bridge(ours, foreign, free_rules=free_rules)
    # Synthetic only: re-pin the fake and use three gestures for the lowered-reserve boundary.
    rb.dump["config"]["bridgeid"] = BACK
    rb.dump["rules"]["110"]["status"] = "disabled"
    rb.dump["resourcelinks"][BACK_NIGHTSTAND] = rb.dump["resourcelinks"].pop(MID_CLOSET)
    return rb


def test_reserve_exception_scope_is_the_setting() -> None:
    """The exception is `HUE_BRIDGE_UI_RESERVE_EXCEPTION` (default none); the suite's deployment names Back."""
    assert dict(reserve_exceptions()) == {BACK: ("rules", 2)}
    assert dict(reserve_exceptions({})) == {} and dict(reserve_exceptions({"HUE_BRIDGE_UI_RESERVE_EXCEPTION": ""})) == {}
    assert dict(reserve_exceptions({"HUE_BRIDGE_UI_RESERVE_EXCEPTION": f"{BACK.lower()}:rules:2"})) == {BACK: ("rules", 2)}
    for bad in ("x:rules:2", f"{BACK}:scenes:2", f"{BACK}:rules:9", f"{BACK}:rules", f"{BACK}"):
        with pytest.raises(ValueError, match="HUE_BRIDGE_UI_RESERVE_EXCEPTION"):
            reserve_exceptions({"HUE_BRIDGE_UI_RESERVE_EXCEPTION": bad})


def test_reserve_exception_holds_for_one_plan_on_back(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUE_BRIDGE_UI_IMPORT_BRIDGES", BACK)
    pki = make_pki(tmp_path / "pki", BACK)
    ours, foreign = synthetic_key(), synthetic_key()
    rb = _back_bridge(ours, foreign, free_rules=6)  # 3 compiled: 6 - 5 < 3 refuses; 6 - 2 >= 3 fits
    with _writer(rb, ours, tmp_path, pki, BACK) as (w, be):
        with pytest.raises(ImportCapacity) as e:
            flow.propose_import(be, BACK, BACK_NIGHTSTAND)  # the reserve (5): short by 2
        assert e.value.slots_to_free == 2
        iid, p = flow.propose_import(be, BACK, BACK_NIGHTSTAND, reserve_exception=True)
        assert p.compiled_rules == 3 and p.reserve == 2
        r = flow.start_trial(be, BACK, iid)
        rec = w.store.import_record(iid)
        assert rec is not None and rec[1] == "trial"
        assert sum(1 for o in r.ops if o.kind is OpKind.create and o.addr.cls is Class.rules) == 3
        # the exception is spent: the record left `diffed` with its one plan
        again = Plan(BACK, "again", (Op(OpKind.create, Address(Class.rules, "$ref:z"),
                                        {"name": "z", "conditions": [], "actions": []}),), {"import_id": iid})
        assert w._reserve_exception(again) is None
        flow.restore(be, BACK, iid)


def test_reserve_exception_refused_off_back(irig: IRig) -> None:
    _refused(lambda: flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET, reserve_exception=True),
             "reserve_exception_bridge")


def test_reserve_exception_not_for_a_plan_without_the_grant(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HUE_BRIDGE_UI_IMPORT_BRIDGES", BACK)
    pki = make_pki(tmp_path / "pki", BACK)
    ours, foreign = synthetic_key(), synthetic_key()
    rb = _back_bridge(ours, foreign, free_rules=20)
    with _writer(rb, ours, tmp_path, pki, BACK) as (w, be):
        iid, _ = flow.propose_import(be, BACK, BACK_NIGHTSTAND)  # no grant asked
        # shaped as a step-5 plan (an adopt of this import first), so only the missing grant refuses it
        probe = Plan(BACK, "p", (Op(OpKind.adopt, Address(Class.rules, "110"), None, import_id=iid),
                                 Op(OpKind.create, Address(Class.rules, "$ref:z"),
                                    {"name": "z", "conditions": [], "actions": []})), {"import_id": iid})
        assert w._reserve_exception(probe) is None
        assert w._reserve_exception(Plan(BACK, "p", probe.ops)) is None  # no import id at all


def test_reserve_exception_grant_not_replayed_by_a_second_plan_while_diffed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The grant is for the step-5 plan only: a plan carrying the import id but no adopt op never gets it, and once
    any plan of the import reached the journal (a failed step 5 included) the record still reads `diffed` but the
    grant is spent."""
    monkeypatch.setenv("HUE_BRIDGE_UI_IMPORT_BRIDGES", BACK)
    pki = make_pki(tmp_path / "pki", BACK)
    ours, foreign = synthetic_key(), synthetic_key()
    rb = _back_bridge(ours, foreign, free_rules=20)
    with _writer(rb, ours, tmp_path, pki, BACK) as (w, be):
        iid, p = flow.propose_import(be, BACK, BACK_NIGHTSTAND, reserve_exception=True)
        side = Plan(BACK, "side", (Op(OpKind.create, Address(Class.rules, "$ref:z"),
                                      {"name": "z", "conditions": [], "actions": []}),), {"import_id": iid})
        assert w._reserve_exception(side) is None  # no adopt op: not the step-5 plan
        step5 = Plan(BACK, "s5", (Op(OpKind.adopt, Address(Class.rules, "110"), None,
                                     import_id=iid),) + side.ops, {"import_id": iid})
        assert w._reserve_exception(step5) == ("rules", 2)
        be.install(p.plan, snapshot={"import_id": iid})  # a plan of this import landed while the record is diffed
        rec = w.store.import_record(iid)
        assert rec is not None and rec[1] == "diffed"
        assert w._reserve_exception(step5) is None  # spent: never a second plan
