"""Import binding lifecycle: seven reproduced findings."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from threading import Event
from typing import Any

import pytest

from hue_bridge_ui.bridge.client import BridgeError
from hue_bridge_ui.cleanup import Door, Fences
from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.cleanup import Predicate, confirmation, digest
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.importer import flow
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteFailed, WriteRefused
from hue_bridge_ui.writer.writer import Op, Plan
from tests.importer.conftest import IRig, MID_CLOSET
from tests.importer.test_import_settle_and_retire import _fire_ours, _kept


def test_unsettled_adopt_without_snapshot_blocks_restore(irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Intent's adoption import id is authoritative even without source_snapshot."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    send, read = irig.w._session.send, irig.w._pre_image
    landed = False

    def lose(method: str, path: str, body: Any = None) -> Any:
        nonlocal landed
        out = send(method, path, body)
        if method == "PUT" and path == f"/rules/{rid}":
            landed = True
            raise BridgeError("response lost")
        return out

    def unreadable(a: Address) -> Any:
        if landed:
            raise BridgeError("settlement read lost")
        return read(a)

    with monkeypatch.context() as m:
        m.setattr(irig.w._session, "send", lose)
        m.setattr(irig.w, "_pre_image", unreadable)
        with pytest.raises(WriteFailed, match="unsettled"):
            irig.w.execute(Plan(DEV_BRIDGE, "probe", (
                Op(OpKind.adopt, Address(Class.rules, rid), {"status": "disabled"}, import_id=iid),)), principal="ace")
    assert irig.w.unsettled_import_plans(iid), "pending adoption disappeared without optional metadata"
    with pytest.raises(WriteRefused, match="restore_unsettled"):
        flow.restore(irig.be, DEV_BRIDGE, iid)
    assert irig.w.store.import_record(iid)[1] == "diffed"
    irig.w._reconcile()
    assert not irig.w.unsettled_import_plans(iid)


def test_restore_and_keep_are_one_serialized_lifecycle(irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep cannot succeed between Restore's state check and its bridge mutations."""
    iid, _ = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    _fire_ours(irig)
    entered, release, keep_started = Event(), Event(), Event()
    revert = irig.w.revert

    def paused(*args: Any, **kwargs: Any) -> Any:
        entered.set()
        assert release.wait(15)
        return revert(*args, **kwargs)

    def try_keep() -> None:
        keep_started.set()
        flow.keep(irig.be, DEV_BRIDGE, iid)

    monkeypatch.setattr(irig.w, "revert", paused)
    with ThreadPoolExecutor(max_workers=2) as pool:
        restoring = pool.submit(flow.restore, irig.be, DEV_BRIDGE, iid)
        try:
            assert entered.wait(15)
            keeping = pool.submit(try_keep)
            assert keep_started.wait(15)
            # The check is synchronous and deterministic: the whole lifecycle, not just revert, owns the lock.
            acquired = irig.w.lock.acquire(blocking=False)
            if acquired:
                irig.w.lock.release()
            assert not acquired, "Restore's check/effects/state transition do not hold the writer lock"
        finally:
            release.set()
        restoring.result(timeout=30)
        with pytest.raises(WriteRefused, match="import_not_in_trial"):
            keeping.result(timeout=30)
    assert irig.w.store.import_record(iid)[1] == "restored"


def _retire(irig: IRig) -> None:
    env = {"HUE_BRIDGE_UI_WRITABLE_BRIDGES": DEV_BRIDGE, "HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES": DEV_BRIDGE}
    door = Door({DEV_BRIDGE: irig.w}, lambda b: "Dev", irig.tmp / "r2-lists", fences=Fences(lambda: env),
                kept=flow.kept_addresses(irig.be))
    listing = door.dry_run(DEV_BRIDGE, "ace")
    rows = [r for r in listing.rows if r.predicate is Predicate.retired_adopted]
    d = digest(rows)
    door.execute(listing.list_id, [f"{r.cls.value}/{r.id}" for r in rows], d, confirmation("Dev", d), "ace")


def test_old_delete_proof_does_not_transfer_to_a_new_binding(irig: IRig) -> None:
    """Identical resources re-created and re-adopted do not inherit historical delete proof."""
    before = irig.structure()
    first, _ = _kept(irig)
    _retire(irig)
    assert flow.settle_retired(irig.be, DEV_BRIDGE, first)
    # Simulate external identical recreation. Release the first bindings via the actual writer before B.
    held = list(irig.w.store.adopted_rows())
    for cls in before:
        irig.rb.dump[cls] = before[cls]
    for _, cls, rid, _ in held:
        irig.w.execute(Plan(DEV_BRIDGE, "release", (
            Op(OpKind.release, Address(Class(cls), rid), import_id=first),)), principal="ace")
    second, _ = _kept(irig)
    assert flow._retire_deleted(irig.w, DEV_BRIDGE, second) == set()
    for row in flow.retire_rows(irig.be, DEV_BRIDGE, second):
        irig.rb.dump[row.address.cls.value].pop(row.address.id)
    assert not flow.settle_retired(irig.be, DEV_BRIDGE, second)


def test_later_adopt_does_not_authorize_earlier_modify(irig: IRig) -> None:
    """The preflight must reject before ANY earlier unauthorized status write."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    before = irig.structure()
    plan = Plan(DEV_BRIDGE, "backwards", (
        Op(OpKind.modify, Address(Class.rules, rid), {"status": "disabled"}, expect_tag=None),
        Op(OpKind.adopt, Address(Class.rules, rid), import_id=iid)))
    rows = len(irig.w.store.all_rows())
    with pytest.raises(WriteRefused):
        irig.w.execute(plan, principal="ace")
    assert irig.structure() == before
    assert len(irig.w.store.all_rows()) == rows


@pytest.mark.parametrize("gone", [False, True])
def test_unreceipted_clip_sensor_prevents_retired(irig: IRig, gone: bool) -> None:
    """Ineligible drifted sensor is not completed retirement (nor is external absence)."""
    iid, _ = _kept(irig)
    sensor = "65"  # unreferenced CLIP memory, still in this synthetic cluster
    irig.rb.dump["sensors"][sensor]["name"] = "reused sensor"
    _retire(irig)  # mandatory rules/bundle deleted, drifted sensor excluded from the door
    if gone:
        irig.rb.dump["sensors"].pop(sensor)
    assert flow.retire_rows(irig.be, DEV_BRIDGE, iid) == []
    assert not flow.settle_retired(irig.be, DEV_BRIDGE, iid)
    assert irig.w.store.import_record(iid)[1] == "kept"


def test_disabled_original_reenabled_after_preview_is_not_adopted(irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Status is not fingerprinted; the write-time read must check preview's status separately."""
    iid, _ = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    install = irig.be.install
    rid = "97"

    def raced(plan: Any, **kwargs: Any) -> Any:
        irig.rb.dump["rules"][rid]["status"] = "enabled"
        return install(plan, **kwargs)

    monkeypatch.setattr(irig.be, "install", raced)
    with pytest.raises(WriteFailed, match="adopt_status_changed"):
        flow.start_trial(irig.be, DEV_BRIDGE, iid)
    assert irig.w.store.adoption(DEV_BRIDGE, Class.rules, rid) is None
    assert irig.rb.dump["rules"][rid]["status"] == "enabled"


def test_untagged_adopted_scene_rechecked_before_rule_post(irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Drift after adoption but before a rule POST must not redirect a scene recall."""
    from hue_bridge_ui.backend import CompileError
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    # A real compiled rule, changing just its action to recall an already-in-cluster untagged scene.
    rule = next(o for o in p.plan.ops if o.addr.cls is Class.rules)
    body = {**rule.body, "actions": [{"address": "/groups/91/action", "method": "PUT", "body": {"scene": "0"}}]}
    compiled = replace(p.plan, ops=tuple(replace(o, body=body) if o is rule else o for o in p.plan.ops))
    prefix = tuple(Op(OpKind.adopt, Address(Class.scenes, "0"), import_id=iid) for _ in range(1))
    adopt = irig.w._one_adopt
    drifted = False

    def replace_scene(*args: Any, **kwargs: Any) -> Any:
        nonlocal drifted
        out = adopt(*args, **kwargs)
        if out.addr == Address(Class.scenes, "0"):
            irig.rb.dump["scenes"]["0"]["name"] = "replacement scene"
            drifted = True
        return out

    monkeypatch.setattr(irig.w, "_one_adopt", replace_scene)
    before = set(irig.rb.dump["rules"])
    with pytest.raises((CompileError, WriteFailed), match="adopted dependency drift"):
        irig.be.install(compiled, prefix=prefix, snapshot={"import_id": iid})
    assert drifted
    assert set(irig.rb.dump["rules"]) == before
