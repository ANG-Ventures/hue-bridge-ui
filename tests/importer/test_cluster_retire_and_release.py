"""Retire and release of an imported cluster: one reproducing test per finding, on the Middle Mid Closet
cluster behind the real TLS pin. Each was seen RED before its fix."""

from __future__ import annotations

import json
from typing import Any

import pytest

from hue_bridge_ui.bridge.client import BridgeError
from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.importer import flow
from hue_bridge_ui.importer.decompile import ImportUnsupported
from hue_bridge_ui.sim.rules import Sim
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteFailed, WriteRefused
from hue_bridge_ui.writer.journal import Journal, pending_plans
from hue_bridge_ui.writer.writer import Op, Plan
from tests.importer.conftest import MID_CLOSET, MID_SWITCH, IRig


def _trial(irig: IRig) -> tuple[str, Any, Any]:
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    r = flow.start_trial(irig.be, DEV_BRIDGE, iid)
    return iid, p, r


def _fire_ours(irig: IRig) -> None:
    for lid in irig.rb.dump["groups"]["91"]["lights"]:
        irig.rb.dump["lights"][lid]["state"]["on"] = True
    irig.rb._group_state("91")
    irig.rb.ext_set(MID_SWITCH, {"buttonevent": 2000})


def test_retire_keeps_a_sensor_a_drifted_cluster_rule_still_reads(irig: IRig) -> None:
    """/rules/99 (reads /sensors/64) re-enabled after Keep is no longer adopted, so it survives the
    Retire and /sensors/64 must not be offered."""
    iid, _, _ = _trial(irig)
    _fire_ours(irig)
    flow.keep(irig.be, DEV_BRIDGE, iid)
    irig.rb.dump["rules"]["99"]["status"] = "enabled"
    got = {f"/{r.address.cls.value}/{r.address.id}" for r in flow.retire_rows(irig.be, DEV_BRIDGE, iid)}
    assert "/rules/99" not in got and "/sensors/64" not in got, sorted(got)
    assert "/sensors/65" in got


def test_keep_ignores_a_foreign_rule_on_a_reused_id(irig: IRig) -> None:
    """Our trial rules deleted, a foreign rule reuses an id and has fired: Keep is refused."""
    iid, _, r = _trial(irig)
    ours = [o.addr.id for o in r.ops if o.kind is OpKind.create and o.addr.cls is Class.rules]
    for rid in ours:
        irig.rb.dump["rules"].pop(rid)
    other = json.loads(json.dumps(irig.rb.dump["rules"]["99"]))  # a foreign rule's body, no tag of ours
    irig.rb.dump["rules"][ours[0]] = {**other, "name": "someone else", "timestriggered": 5}
    with pytest.raises(WriteRefused) as e:
        flow.keep(irig.be, DEV_BRIDGE, iid)
    assert e.value.reason == "keep_before_ours_fired"


def test_status_release_refused_on_a_drifted_rule(irig: IRig) -> None:
    """An adopted rule edited since the adopt is never re-enabled by a
    release (nor by the recovery path); a metadata-only release still ends the binding."""
    iid, p, r = _trial(irig)
    rid = "104"
    irig.rb.dump["rules"][rid]["actions"] = [{"address": "/groups/91/action", "method": "PUT", "body": {"on": False}}]
    before = json.dumps(irig.rb.dump["rules"][rid], sort_keys=True)
    rel = Plan(DEV_BRIDGE, "x", (Op(OpKind.release, Address(Class.rules, rid), {"status": "enabled"}, import_id=iid),))
    with pytest.raises(WriteRefused) as e:
        irig.w.execute(rel, principal="ace")
    assert e.value.reason == "release_adopted_drift"
    with pytest.raises(WriteRefused) as e2:
        flow._release_failed(irig.be, DEV_BRIDGE, r.receipt_id, "ace")  # the crash-recovery path
    assert e2.value.reason == "release_adopted_drift"
    assert json.dumps(irig.rb.dump["rules"][rid], sort_keys=True) == before
    irig.w.execute(Plan(DEV_BRIDGE, "x", (Op(OpKind.release, Address(Class.rules, rid), import_id=iid),)),
                   principal="ace")
    assert irig.w.store.adoption(DEV_BRIDGE, Class.rules, rid) is None


def test_a_released_scene_is_foreign_to_the_rest_of_the_plan(irig: IRig) -> None:
    """Release(S) then a rule recalling S, one plan: refused (S is foreign from the release on)."""
    iid, p, _ = _trial(irig)
    sc = p.read.cluster.scenes[0]
    rule = {"name": "recall", "status": "enabled",
            "conditions": [{"address": f"/sensors/{MID_SWITCH}/state/buttonevent", "operator": "eq", "value": "1002"},
                           {"address": f"/sensors/{MID_SWITCH}/state/lastupdated", "operator": "dx"}],
            "actions": [{"address": "/groups/91/action", "method": "PUT", "body": {"scene": sc}}]}
    plan = Plan(DEV_BRIDGE, "x", (Op(OpKind.release, Address(Class.scenes, sc), import_id=iid),
                                  Op(OpKind.create, Address(Class.rules, "$ref:r"), rule)))
    n = len(irig.rb.dump["rules"])
    with pytest.raises(WriteRefused):
        irig.w.execute(plan, principal="ace")
    assert len(irig.rb.dump["rules"]) == n
    assert irig.w.store.adoption(DEV_BRIDGE, Class.scenes, sc) is not None


def test_cluster_memory_read_outside_the_cluster_refuses(irig: IRig) -> None:
    """A foreign rule outside the cluster reads /sensors/64: the import refuses."""
    body = json.loads(json.dumps(irig.rb.dump["rules"]["99"]))
    body.update(name="outside reader", conditions=[{"address": "/sensors/64/state/status", "operator": "eq", "value": "0"}],
                actions=[{"address": "/groups/91/action", "method": "PUT", "body": {"on": True}}])
    irig.rb.dump["rules"]["900"] = body
    with pytest.raises(ImportUnsupported) as e:
        flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    assert e.value.construct == "outside_rule:same_trigger:900"


def test_stale_import_never_releases_another_imports_binding(irig: IRig) -> None:
    """A's plan replayed after B adopted the same cluster releases nothing of B's."""
    iid_a, _, ra = _trial(irig)
    flow.restore(irig.be, DEV_BRIDGE, iid_a)
    iid_b, p, _ = _trial(irig)
    assert flow._release_failed(irig.be, DEV_BRIDGE, ra.receipt_id, "ace") is None
    assert {r: irig.rb.dump["rules"][r]["status"] for r in p.enabled} == dict.fromkeys(p.enabled, "disabled")
    flow.restore(irig.be, DEV_BRIDGE, iid_b)


def test_restore_resumes_after_a_release_already_landed(irig: IRig) -> None:
    """One binding already released (an interrupted Restore, or an adopt that was never
    projected): the revert skips it instead of refusing `not_adopted`, and the originals come back."""
    iid, p, _ = _trial(irig)
    irig.w.execute(Plan(DEV_BRIDGE, "x", (Op(OpKind.release, Address(Class.sensors, "65"), import_id=iid),)),
                   principal="ace")
    flow.restore(irig.be, DEV_BRIDGE, iid)
    assert {r: irig.rb.dump["rules"][r]["status"] for r in p.enabled} == dict.fromkeys(p.enabled, "enabled")
    assert irig.w.store.adopted_rows() == []


def test_disable_with_a_failed_readback_stays_unsettled(irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The status PUT landed, the readback failed: the plan is NOT closed without that op (the
    reconciler settles it on reopen)."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    real = irig.w._pre_image
    calls: dict[str, int] = {}

    def flaky(addr: Address) -> Any:
        key = f"{addr.cls.value}/{addr.id}"
        calls[key] = calls.get(key, 0) + 1
        if key == "rules/101" and calls[key] == 2:  # the readback after /rules/101's disable
            raise BridgeError("readback lost")
        return real(addr)

    monkeypatch.setattr(irig.w, "_pre_image", flaky)
    with pytest.raises(WriteFailed) as e:
        flow.start_trial(irig.be, DEV_BRIDGE, iid)
    assert "unsettled" in str(e.value)
    assert irig.rb.dump["rules"]["101"]["status"] == "disabled"
    assert pending_plans(Journal(irig.tmp / "j" / "j.jsonl", lock=False)), "plan closed without the landed op"


def test_restore_refuses_while_the_adopt_plan_is_unsettled(irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unsettled step-5 plan (open in the journal, no receipt yet) blocks Restore, and the
    import stays `diffed`; never `restored` with an original left disabled."""
    iid, _ = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    real = irig.w._pre_image
    calls: dict[str, int] = {}

    def flaky(addr: Address) -> Any:
        key = f"{addr.cls.value}/{addr.id}"
        calls[key] = calls.get(key, 0) + 1
        if key == "rules/101" and calls[key] == 2:
            raise BridgeError("readback lost")
        return real(addr)

    monkeypatch.setattr(irig.w, "_pre_image", flaky)
    with pytest.raises(WriteFailed):
        flow.start_trial(irig.be, DEV_BRIDGE, iid)
    monkeypatch.setattr(irig.w, "_pre_image", real)
    with pytest.raises(WriteRefused) as e:
        flow.restore(irig.be, DEV_BRIDGE, iid)
    assert e.value.reason == "restore_unsettled"
    rec = irig.w.store.import_record(iid)
    assert rec is not None and rec[1] == "diffed"


def test_restore_resumes_past_an_already_released_binding(irig: IRig) -> None:
    """A binding the import already released (here /rules/101, back to `enabled`) is skipped by the
    pre-flight as by the inverse, so Restore still restores the rest instead of `preflight_diverged`."""
    iid, _ = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    irig.w.execute(Plan(DEV_BRIDGE, "partial", (Op(OpKind.release, Address(Class.rules, "101"),
                                                   {"status": "enabled"}, import_id=iid),)), principal="ace")
    assert irig.w.store.adoption(DEV_BRIDGE, Class.rules, "101") is None
    flow.restore(irig.be, DEV_BRIDGE, iid)
    assert irig.w.store.adopted_rows() == []
    rec = irig.w.store.import_record(iid)
    assert rec is not None and rec[1] == "restored"


def test_sim_fires_a_rule_once_when_two_delays_expire_together() -> None:
    """Two `stable` delays of one rule expire at the same instant: ONE fire, and no
    second fire on a later tick. (Two `ddx` conditions never fire in the v1 engine, frozen oracle included: a timer
    passes `ddx_hit` to its own condition only.)"""
    dump: dict[str, Any] = {"config": {}, "groups": {}, "lights": {"1": {"state": {"on": False}}},
                            "sensors": {"1": {"type": "CLIPGenericFlag", "state": {"flag": False}}},
                            "rules": {"5": {"status": "enabled", "conditions": [
                                {"address": "/sensors/1/state/flag", "operator": "stable", "value": "PT00:00:01"},
                                {"address": "/sensors/1/state/flag", "operator": "stable", "value": "PT00:00:01"}],
                                "actions": [{"address": "/lights/1/state", "body": {"on": True}}]}}}
    sim = Sim(dump)
    sim.ext_set("1", {"flag": True})
    sim.advance(3.0)
    assert [rid for _, rid in sim.fired] == ["5"]
