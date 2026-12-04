"""Import settle and retire: one reproducing test per offline finding."""

from __future__ import annotations

from typing import Any

import pytest

from hue_bridge_ui.bridge.client import BridgeError
from hue_bridge_ui.cleanup import Door, Fences
from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.cleanup import Predicate, confirmation, digest
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.importer import flow
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteFailed
from hue_bridge_ui.writer.journal import Journal, pending_plans
from hue_bridge_ui.writer.session import BridgeRejected
from hue_bridge_ui.writer.writer import Op, Plan
from tests.importer.conftest import MID_CLOSET, MID_SWITCH, IRig


def _fire_ours(irig: IRig) -> None:
    for lid in irig.rb.dump["groups"]["91"]["lights"]:
        irig.rb.dump["lights"][lid]["state"]["on"] = True
    irig.rb._group_state("91")
    irig.rb.ext_set(MID_SWITCH, {"buttonevent": 2000})


def _kept(irig: IRig) -> tuple[str, Any]:
    iid, _ = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    r = flow.start_trial(irig.be, DEV_BRIDGE, iid)
    _fire_ours(irig)
    flow.keep(irig.be, DEV_BRIDGE, iid)
    return iid, r


def test_disable_with_lost_response_and_failed_settle_read_stays_unsettled(
        irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The status PUT landed, its response AND the settlement read were lost. The plan stays open
    in the journal (reconciled on reopen), never closed with an `unknown` op that holds no binding."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    send = irig.w._session.send
    real = irig.w._pre_image
    lost = {"put": False}

    def lose_response(method: str, path: str, body: object = None) -> object:
        out = send(method, path, body)  # type: ignore[arg-type]
        if method == "PUT" and path == f"/rules/{rid}":
            lost["put"] = True
            raise BridgeError("response lost")
        return out

    def unreadable(addr: Address) -> Any:
        if lost["put"] and addr.cls is Class.rules and addr.id == rid:
            raise BridgeError("settlement read lost")
        return real(addr)

    monkeypatch.setattr(irig.w._session, "send", lose_response)
    monkeypatch.setattr(irig.w, "_pre_image", unreadable)
    plan = Plan(DEV_BRIDGE, "probe", (Op(OpKind.adopt, Address(Class.rules, rid), {"status": "disabled"},
                                         import_id=iid),))
    with pytest.raises(WriteFailed, match="unsettled"):
        irig.w.execute(plan, principal="ace")
    assert irig.rb.dump["rules"][rid]["status"] == "disabled"
    assert pending_plans(Journal(irig.tmp / "j" / "j.jsonl", lock=False)), "plan closed without the landed op"


def test_failed_install_keeps_originals_disabled_while_replacement_cleanup_unfinished(
        irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A replacement rule landed, a later create failed and its cleanup DELETE failed. The
    originals are NOT re-enabled while that replacement is still live (both automations would run)."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    send = irig.w._session.send
    posts = {"rules": 0}

    def flaky(method: str, path: str, body: object = None) -> object:
        if method == "POST" and path == "/rules":
            posts["rules"] += 1
            if posts["rules"] == 2:
                raise BridgeRejected(method, path, [{"error": {"type": 301, "description": "rule full"}}])
        if method == "DELETE":
            raise BridgeRejected(method, path, [{"error": {"type": 901, "description": "internal"}}])
        return send(method, path, body)  # type: ignore[arg-type]

    monkeypatch.setattr(irig.w._session, "send", flaky)
    before = set(irig.rb.dump["rules"])
    with pytest.raises(Exception):
        flow.start_trial(irig.be, DEV_BRIDGE, iid)
    ours = set(irig.rb.dump["rules"]) - before
    assert posts["rules"] >= 2 and ours, "fixture: a replacement rule must still be live"
    assert {r: irig.rb.dump["rules"][r]["status"] for r in p.enabled} == dict.fromkeys(p.enabled, "disabled")
    assert any(k == "import_release_held" for k, _, _ in irig.alerts)


def test_retire_rows_never_return_another_imports_adoptions(irig: IRig) -> None:
    """Kept A reverted, B adopted the same cluster: A's stale kept record lists none of B's
    originals for Retire, and the door's `kept` hook does not hold them for A."""
    iid_a, ra = _kept(irig)
    irig.w.revert(ra.receipt_id, principal="ace", force=True, confirm=f"force {ra.receipt_id}")
    iid_b, _ = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, iid_b)
    assert flow.retire_rows(irig.be, DEV_BRIDGE, iid_a) == []
    assert flow.kept_addresses(irig.be)(DEV_BRIDGE) == frozenset()
    flow.restore(irig.be, DEV_BRIDGE, iid_b)


def test_surviving_resource_of_a_retired_import_still_drift_checks(irig: IRig) -> None:
    """After Retire, a resource Retire never deleted (a scene) that then disappears is
    `adopted_drift`; only receipt-proven Retire deletes are history."""
    iid, _ = _kept(irig)
    env = {"HUE_BRIDGE_UI_WRITABLE_BRIDGES": DEV_BRIDGE, "HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES": DEV_BRIDGE}
    door = Door({DEV_BRIDGE: irig.w}, lambda b: "Dev", irig.tmp / "retire-lists", fences=Fences(lambda: env),
                kept=flow.kept_addresses(irig.be))
    lst = door.dry_run(DEV_BRIDGE, "ace")
    selected = [r for r in lst.rows if r.predicate is Predicate.retired_adopted]
    keys = [f"{r.cls.value}/{r.id}" for r in selected]
    d = digest(selected)
    door.execute(lst.list_id, keys, d, confirmation("Dev", d), "ace")
    assert flow.settle_retired(irig.be, DEV_BRIDGE, iid)
    scene = next(sid for _, cls, sid, _ in irig.w.store.adopted_rows() if cls == "scenes")
    irig.rb.dump["scenes"].pop(scene)  # an external delete of a survivor
    found = flow.check_imports(irig.be, DEV_BRIDGE, lambda *a: None)
    assert ("adopted_drift", f"/scenes/{scene}: gone") in found, found


@pytest.mark.parametrize("field,value", [("owner", "someone-else"), ("name", "replacement"), ("status", "enabled")])
def test_adopted_status_modify_rechecks_identity_at_write_time(irig: IRig, field: str, value: str) -> None:
    """The adopted rule's owner changes after preflight: the ordinary status modify refuses
    `adopted_drift` on its write-time read instead of enabling a now-foreign rule."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    rid = p.enabled[0]

    def gate(*args: object) -> None:
        irig.rb.dump["rules"][rid][field] = value

    plan = Plan(DEV_BRIDGE, "x", (Op(OpKind.modify, Address(Class.rules, rid), {"status": "enabled"},
                                     expect_tag=None),))
    with pytest.raises(WriteFailed, match="adopted_drift"):
        irig.w.execute(plan, principal="ace", gate=gate)
    assert irig.rb.dump["rules"][rid]["status"] == (value if field == "status" else "disabled")
