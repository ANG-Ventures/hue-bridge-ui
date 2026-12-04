"""Original deleted out of band: an adopted original that is gone from the bridge
ends its binding at release (`original_absent`, GET evidence recorded, no restore write), and the revert removes
only the receipt's own creates that pass the identity triple (owner, ha: tag, in the receipt). A live run
wedged on exactly this: the revert refused `target_missing` and nothing could settle the rig.
"""
from __future__ import annotations

from typing import Any

import pytest

from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpKind, OpOutcome
from hue_bridge_ui.importer import flow
from tests._fixtures import DEV_BRIDGE
from tests.importer.conftest import MID_CLOSET, IRig
from tests.importer.test_import_settle_and_retire import _kept


def _creates(r: Any) -> list[Address]:
    return [o.addr.resource for o in r.ops if o.kind is OpKind.create and o.outcome is OpOutcome.ok]


def _put_paths(irig: IRig) -> list[str]:
    return [p for (m, p, _b, _k) in irig.rb.writes if m == "PUT"]


def test_kept_revert_with_an_original_deleted_out_of_band_releases(irig: IRig) -> None:
    iid, r = _kept(irig)
    gone = next(o.addr.id for o in r.ops if o.kind is OpKind.adopt and o.addr.cls is Class.rules
                and (o.pre_image or {}).get("status") == "enabled")
    irig.rb.dump["rules"].pop(gone)  # Sam deletes the original in iConnectHue while Hue Bridge UI holds the binding
    n_put = len(_put_paths(irig))
    out = irig.w.revert(r.receipt_id, principal="ace", force=True, confirm=f"force {r.receipt_id}")
    assert out.source_snapshot.get("close_reason") == "original_absent"
    evidence = out.source_snapshot["original_absent"]
    assert set(evidence) == {f"/rules/{gone}"} and evidence[f"/rules/{gone}"]["get"] == "absent"
    assert irig.w.store.adopted_rows() == []  # every binding ended, the absent one included
    for a in _creates(r):
        assert a.id not in irig.rb.dump[a.cls.value], a  # the replacement set is gone
    assert gone not in irig.rb.dump["rules"]  # release only: nothing re-created
    assert f"/rules/{gone}" not in _put_paths(irig)[n_put:]  # and no restore write at the absent original
    rel = [o for o in out.ops if o.kind is OpKind.release and o.addr.id == gone]
    assert len(rel) == 1 and rel[0].outcome is OpOutcome.ok


def test_trial_restore_with_an_absent_original_needs_no_force(irig: IRig) -> None:
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    r = flow.start_trial(irig.be, DEV_BRIDGE, iid)
    gone, *rest = p.enabled
    irig.rb.dump["rules"].pop(gone)
    out = flow.restore(irig.be, DEV_BRIDGE, iid)
    assert out is not None and out.source_snapshot.get("close_reason") == "original_absent"
    assert {x: irig.rb.dump["rules"][x]["status"] for x in rest} == dict.fromkeys(rest, "enabled")
    assert irig.w.store.adopted_rows() == []
    assert irig.w.store.import_record(iid)[1] == "restored"  # type: ignore[index]
    assert not any(a.id in irig.rb.dump[a.cls.value] for a in _creates(r))


def test_a_create_failing_the_identity_triple_is_retained_and_surfaced(irig: IRig) -> None:
    iid, r = _kept(irig)
    gone = next(o.addr.id for o in r.ops if o.kind is OpKind.adopt and o.addr.cls is Class.rules)
    irig.rb.dump["rules"].pop(gone)
    ours_link = next(a for a in _creates(r) if a.cls is Class.resourcelinks)
    body = irig.rb.dump["resourcelinks"][ours_link.id]
    body["owner"] = "someone-else"  # our tag in the name, but not our owner: not provably ours
    out = irig.w.revert(r.receipt_id, principal="ace", force=True, confirm=f"force {r.receipt_id}")
    assert ours_link.id in irig.rb.dump["resourcelinks"]  # never deleted
    assert f"/resourcelinks/{ours_link.id}" in {x["path"] for x in out.source_snapshot["retained"]}
    assert any(k == "revert_retained" for k, _b, _d in irig.alerts)
    assert out.source_snapshot.get("close_reason") == "original_absent"
    for x in out.source_snapshot["retained"]:  # retained = still on the bridge, never deleted
        _e, cls, rid = x["path"].split("/")
        assert rid in irig.rb.dump[cls], x
    assert irig.w.store.adopted_rows() == []


def test_a_transient_miss_is_re_read_before_declaring_the_original_absent(
        irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    iid, r = _kept(irig)
    rid = next(o.addr.id for o in r.ops if o.kind is OpKind.adopt and o.addr.cls is Class.rules
               and (o.pre_image or {}).get("status") == "enabled")
    real = irig.w._read
    missed = {"n": 0}

    def flaky(a: Address) -> Any:
        if a.cls is Class.rules and a.id == rid and missed["n"] == 0:
            missed["n"] += 1
            return None  # one stale miss on the write-time read
        return real(a)

    monkeypatch.setattr(irig.w, "_read", flaky)
    out = irig.w.revert(r.receipt_id, principal="ace", force=True, confirm=f"force {r.receipt_id}")
    assert missed["n"] == 1
    assert "original_absent" not in out.source_snapshot
    assert irig.rb.dump["rules"][rid]["status"] == "enabled"  # the present original got its status back


def test_reopened_writer_settles_an_absent_release_intent(irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A crash after the `original_absent` intent and before its outcome: the reconciler settles it `ok` (the
    original is still absent, nothing to restore), so the binding ends and nothing stays open."""
    iid, r = _kept(irig)
    gone = next(o.addr.id for o in r.ops if o.kind is OpKind.adopt and o.addr.cls is Class.rules)
    irig.rb.dump["rules"].pop(gone)
    real_log = irig.w._log

    class Crash(Exception):
        pass

    def log(kind: Any, payload: dict[str, Any]) -> Any:
        if kind.value == "outcome" and payload.get("original_absent"):
            raise Crash
        return real_log(kind, payload)

    monkeypatch.setattr(irig.w, "_log", log)
    with pytest.raises(Crash):
        irig.w.revert(r.receipt_id, principal="ace", force=True, confirm=f"force {r.receipt_id}")
    monkeypatch.setattr(irig.w, "_log", real_log)
    rec = irig.w._reconcile()
    assert any(o.kind is OpKind.release and o.addr.id == gone and o.outcome is OpOutcome.ok
               for x in rec for o in x.ops)
    assert not irig.w.store.adoption(DEV_BRIDGE, Class.rules, gone)
