"""Import bindings kept current (three mechanisms).

A. bindings kept current: status modifies projected, a receipt-proven delete ends the binding, the executed plan
   prefix's adoptions are visible to the write-time identity check.
B. fences/lifecycle: the import fence gates a status modify on an adopted original at write time; Restore finds a
   plan through its adoption legs and never records `restored` while a binding of the import remains.
C. retire_rows never offers a physical (non-CLIP) sensor.
"""
from __future__ import annotations

from typing import Any

import pytest

from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.adopt import adoption_legs
from hue_bridge_ui.core.ownership import Ownership, classify
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.importer import flow
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteFailed, WriteRefused
from hue_bridge_ui.writer.writer import Op, Plan
from tests.importer.conftest import MID_CLOSET, MID_SWITCH, IRig
from tests.importer.test_import_settle_and_retire import _kept
from tests.importer.test_import_bindings_lifecycle import _retire


def _status(irig: IRig, rid: str, status: str) -> Any:
    return irig.w.execute(Plan(DEV_BRIDGE, "probe", (
        Op(OpKind.modify, Address(Class.rules, rid), {"status": status}, expect_tag=None),)), principal="ace")


# ---------------------------------------------------------------- A: bindings kept current
def test_verified_status_modify_is_projected_into_the_binding(irig: IRig) -> None:
    """Adopt enabled->disabled, modify to enabled; the binding expects `enabled`,
    keeps the original pre-image, and reverting the modify (and then Restore) is not refused as drift."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    rid = p.enabled[0]
    m = _status(irig, rid, "enabled")
    held = irig.w.store.adoption(DEV_BRIDGE, Class.rules, rid)
    assert held is not None and held.adopt is not None
    assert held.adopt.written_status == "enabled"
    assert (held.pre_image or {}).get("status") == "enabled"  # the original pre-image, for restore
    live = irig.be.view(DEV_BRIDGE).get(Address(Class.rules, rid))
    assert live is not None and adoption_legs(live, held) == []
    irig.w.revert(m.receipt_id, principal="ace")  # the inverse status write is ours, not drift
    assert irig.rb.dump["rules"][rid]["status"] == "disabled"
    flow.restore(irig.be, DEV_BRIDGE, iid)
    assert irig.rb.dump["rules"][rid]["status"] == "enabled"
    assert irig.w.store.adoption(DEV_BRIDGE, Class.rules, rid) is None


def test_status_projection_survives_reprojection(irig: IRig) -> None:
    """The projected status is part of state.db: a projection rebuilt from the journal holds the same binding."""
    from hue_bridge_ui.writer.journal import Journal, ReceiptStore
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    rid = p.enabled[0]
    _status(irig, rid, "enabled")
    fresh = ReceiptStore(irig.tmp / "rebuilt.db")
    try:
        fresh.roll_forward(Journal(irig.tmp / "j" / "j.jsonl", lock=False))
        held = fresh.adoption(DEV_BRIDGE, Class.rules, rid)
        assert held is not None and held.adopt is not None and held.adopt.written_status == "enabled"
    finally:
        fresh.close()


@pytest.mark.parametrize("cls,rid", [(Class.rules, "99"), (Class.sensors, "65")])
def test_retire_delete_ends_the_binding_so_a_reused_id_is_ours(irig: IRig, cls: Class, rid: str) -> None:
    """Retire deletes an adopted original; the bridge hands its id to our next
    create; that create classifies `ours` and its receipt reverts."""
    iid, _ = _kept(irig)
    _retire(irig)
    assert rid not in irig.rb.dump[cls.value], "fixture: Retire must have deleted the original"
    assert irig.w.store.adoption(DEV_BRIDGE, cls, rid) is None
    # the next create gets the freed id (Hue reuses the lowest free id)
    mem = {"name": "reuse probe", "type": "CLIPGenericStatus", "modelid": "probe", "manufacturername": "Hue Bridge UI",
           "swversion": "1", "uniqueid": "reuse-probe"}
    ops: list[Op] = []
    if cls is Class.rules:
        ops.append(Op(OpKind.create, Address(Class.sensors, "$ref:m"), mem))
        ops.append(Op(OpKind.create, Address(Class.rules, "$ref:a"), {
            "name": "reuse probe", "conditions": [{"address": "/sensors/$ref:m/state/status", "operator": "eq",
                                                   "value": "7"}],
            "actions": [{"address": "/sensors/$ref:m/state", "method": "PUT", "body": {"status": 0}}]}))
    else:
        ops.append(Op(OpKind.create, Address(Class.sensors, "$ref:a"), mem))
    _force_next_id(irig, cls, rid)
    r = irig.w.execute(Plan(DEV_BRIDGE, "reuse", tuple(ops)), principal="ace")
    assert r.ops[-1].addr.id == rid
    view = irig.be.view(DEV_BRIDGE)
    live = view.get(Address(cls, rid))
    assert live is not None and classify(live, view.ctx()).ownership is Ownership.ours
    irig.w.revert(r.receipt_id, principal="ace")
    assert rid not in irig.rb.dump[cls.value]


def _force_next_id(irig: IRig, cls: Class, rid: str) -> None:
    """Make the fake bridge hand `rid` to the next POST of `cls` (a real bridge reuses freed ids)."""
    rb = irig.rb
    orig = rb._new_id

    def nxt(c: str) -> str:
        if c == cls.value:
            rb._new_id = orig  # type: ignore[method-assign]
            return rid
        return orig(c)
    rb._new_id = nxt  # type: ignore[method-assign]


def test_plan_prefix_adoption_is_checked_at_write_time(irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Adopt (metadata only) then disable in ONE plan; the rule is replaced by an untagged one after
    the adopt and before the modify reads it: the modify refuses `adopted_drift` instead of writing it."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    adopt = irig.w._one_adopt

    def swap(*args: Any, **kwargs: Any) -> Any:
        out = adopt(*args, **kwargs)
        if out.addr == Address(Class.rules, rid):
            irig.rb.dump["rules"][rid] = {**irig.rb.dump["rules"][rid], "name": "untagged replacement"}
        return out

    monkeypatch.setattr(irig.w, "_one_adopt", swap)
    plan = Plan(DEV_BRIDGE, "prefix", (
        Op(OpKind.adopt, Address(Class.rules, rid), import_id=iid, expect_status="enabled"),
        Op(OpKind.modify, Address(Class.rules, rid), {"status": "disabled"}, expect_tag=None)))
    with pytest.raises(WriteFailed, match="adopted_drift"):
        irig.w.execute(plan, principal="ace")
    assert irig.rb.dump["rules"][rid]["status"] == "enabled"


# ---------------------------------------------------------------- B: fences and lifecycle
def test_import_fence_gates_an_adopted_status_modify_at_write_time(irig: IRig,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    """Trial open, then HUE_BRIDGE_UI_IMPORT_BRIDGES closed: re-enabling an adopted original refuses."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    rid = p.enabled[0]
    monkeypatch.setenv("HUE_BRIDGE_UI_IMPORT_BRIDGES", "")
    with pytest.raises((WriteRefused, WriteFailed), match="bridge_not_importable"):
        _status(irig, rid, "enabled")
    assert irig.rb.dump["rules"][rid]["status"] == "disabled"


@pytest.mark.parametrize("release_body", [{"status": "enabled"}, None], ids=["status", "metadata_only"])
def test_release_then_modify_same_plan_refused_foreign_structural(irig: IRig,
                                                                  release_body: dict[str, str] | None) -> None:
    """Not a bug, pinned: a release records the plan overlay as None, so a later modify of the
    released original in the SAME plan classifies foreign and is refused in validation, before any send. The
    metadata-only release leaves the status unchanged, so only the overlay makes it foreign (a
    status-carrying release also moves the simulated status off the binding's)."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    rid = p.enabled[0]
    assert irig.rb.dump["rules"][rid]["status"] == "disabled"
    plan = Plan(DEV_BRIDGE, "release-then-modify", (
        Op(OpKind.release, Address(Class.rules, rid), release_body, expect_tag=None, import_id=iid),
        Op(OpKind.modify, Address(Class.rules, rid), {"status": "disabled"}, expect_tag=None)))
    with pytest.raises(WriteRefused, match=f"OWNERSHIP.*foreign_structural.*/rules/{rid}"):
        irig.w.execute(plan, principal="ace")
    assert irig.rb.dump["rules"][rid]["status"] == "disabled"  # nothing sent: the release did not run either
    assert irig.w.store.adoption(DEV_BRIDGE, Class.rules, rid) is not None


def test_a_plan_never_carries_legs_of_two_imports(irig: IRig) -> None:
    """Adopt legs of imports A and B in one source-less plan would let Restore(A) release B's
    original (observed on 04c95b6: B's binding gone, its rule re-enabled, B's record still `diffed`). Refused."""
    a, pa = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    b, pb = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    ra, rb_ = pa.enabled[0], pb.enabled[1]
    with pytest.raises(WriteRefused, match="plan_mixes_imports"):
        irig.w.execute(Plan(DEV_BRIDGE, "mixed", (
            Op(OpKind.adopt, Address(Class.rules, ra), {"status": "disabled"}, import_id=a),
            Op(OpKind.adopt, Address(Class.rules, rb_), {"status": "disabled"}, import_id=b))), principal="ace")
    with pytest.raises(WriteRefused, match="plan_mixes_imports"):  # a snapshot naming another import
        irig.w.execute(Plan(DEV_BRIDGE, "mixed", (
            Op(OpKind.adopt, Address(Class.rules, ra), {"status": "disabled"}, import_id=a),), {"import_id": b}),
            principal="ace")
    assert irig.rb.dump["rules"][ra]["status"] == irig.rb.dump["rules"][rb_]["status"] == "enabled"
    assert irig.w.store.adoption(DEV_BRIDGE, Class.rules, ra) is None
    assert irig.w.store.adoption(DEV_BRIDGE, Class.rules, rb_) is None


def test_restore_finds_a_plan_through_its_adoption_legs(irig: IRig) -> None:
    """An adopt bound through Op.import_id with no source snapshot is released by Restore."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    irig.w.execute(Plan(DEV_BRIDGE, "probe", (
        Op(OpKind.adopt, Address(Class.rules, rid), {"status": "disabled"}, import_id=iid),)), principal="ace")
    flow.restore(irig.be, DEV_BRIDGE, iid)
    assert irig.rb.dump["rules"][rid]["status"] == "enabled"
    assert irig.w.store.adoption(DEV_BRIDGE, Class.rules, rid) is None
    assert irig.w.store.import_record(iid)[1] == "restored"


def test_restore_is_not_recorded_while_a_binding_remains(irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A Restore that leaves a binding of the import does not record `restored`."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    monkeypatch.setattr(irig.w, "revert", lambda *a, **k: None)  # a revert that released nothing
    with pytest.raises(WriteRefused, match="restore_bindings_remain"):
        flow.restore(irig.be, DEV_BRIDGE, iid)
    assert irig.w.store.import_record(iid)[1] == "trial"


# ---------------------------------------------------------------- C: physical devices
def test_retire_rows_never_offer_a_physical_sensor(irig: IRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """a kept import holding a binding on a physical ZLLSwitch (the product refuses to adopt one; the
    binding is injected so the predicate itself is tested) whose replacements are gone: the switch is never a
    `retired_adopted` row, only CLIP sensors are."""
    from hue_bridge_ui.core.receipts import AdoptLeg, OpOutcome, ReceiptOp
    assert str(irig.rb.dump["sensors"][MID_SWITCH].get("type", "")).startswith("ZLL"), "fixture: physical switch"
    iid, r = _kept(irig)
    for o in r.ops:  # our replacement rules (and the rest of ours) removed out of band
        if o.kind is OpKind.create:
            irig.rb.dump[o.addr.cls.value].pop(o.addr.id, None)
    b_, st_, rec = irig.w.store.import_record(iid)
    widened = (b_, st_, {**rec, "cluster": [*rec["cluster"], f"/sensors/{MID_SWITCH}"]})
    real_rec = irig.w.store.import_record
    monkeypatch.setattr(irig.w.store, "import_record", lambda x: widened if x == iid else real_rec(x))
    body = dict(irig.rb.dump["sensors"][MID_SWITCH])
    switch = ReceiptOp(Address(Class.sensors, MID_SWITCH), OpKind.adopt, body, body, OpOutcome.ok, frozenset(), None,
                       AdoptLeg(None, iid, None))
    real = irig.w.store.adoption
    monkeypatch.setattr(irig.w.store, "adoption", lambda b, c, i: switch if (c, i) == (Class.sensors, MID_SWITCH)
                        else real(b, c, i))
    # every rule naming the switch is gone too, so only the type filter keeps it
    for rid in [k for k, v in irig.rb.dump["rules"].items() if f"/sensors/{MID_SWITCH}/" in str(v)]:
        irig.rb.dump["rules"].pop(rid)
    for g in irig.rb.dump["groups"].values():  # a group listing the switch is a surviving referrer too
        if MID_SWITCH in (g.get("sensors") or []):
            g["sensors"] = [x for x in g["sensors"] if x != MID_SWITCH]
    rows = flow.retire_rows(irig.be, DEV_BRIDGE, iid)
    assert Address(Class.sensors, MID_SWITCH) not in {x.address for x in rows}


# ---------------------------------------------------------------- harness
def test_a_raising_teardown_revert_still_withholds_planter_cleanup() -> None:
    """The live canary's teardown revert raises; the adopted originals are still withheld from the
    planter's exit (the withholding sits in a nested finally)."""
    import ast
    import inspect
    from types import SimpleNamespace
    from tests.e2e import test_p4d_import as t
    cp = SimpleNamespace(rows=[1, 2])
    w = SimpleNamespace(store=SimpleNamespace(adopted_rows=lambda: [("b", "rules", "1", "rc")]))
    with pytest.raises(RuntimeError, match="withheld"):
        t.withhold_if_adopted(w, cp)
    assert cp.rows == []
    # the call sits in the `finalbody` of a try whose body holds the revert loop
    tree = ast.parse(inspect.getsource(t.test_import_canary))
    # a DIRECT statement of the finally whose try body IS the teardown revert loop (an outer try that merely contains
    # both does not count: the canary body has its own revert calls)
    nested = [n for n in ast.walk(tree) if isinstance(n, ast.Try) and n.finalbody
              and any(isinstance(x, ast.Expr) and "withhold_if_adopted" in ast.unparse(x) for x in n.finalbody)
              and len(n.body) == 1 and isinstance(n.body[0], ast.For) and "w.revert" in ast.unparse(n.body[0])]
    assert nested, "withhold_if_adopted is not in a finally around the teardown revert"


def test_adopt_then_status_modify_in_one_plan_projects_the_modify(irig: IRig) -> None:
    """A metadata-only adopt followed by a status modify in ONE plan: the binding expects the modified status."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    irig.w.execute(Plan(DEV_BRIDGE, "prefix", (
        Op(OpKind.adopt, Address(Class.rules, rid), import_id=iid, expect_status="enabled"),
        Op(OpKind.modify, Address(Class.rules, rid), {"status": "disabled"}, expect_tag=None))), principal="ace")
    held = irig.w.store.adoption(DEV_BRIDGE, Class.rules, rid)
    assert held is not None and held.adopt is not None and held.adopt.written_status == "disabled"
    live = irig.be.view(DEV_BRIDGE).get(Address(Class.rules, rid))
    assert live is not None and adoption_legs(live, held) == []


def test_a_legacy_binding_left_by_retire_is_history_not_drift(irig: IRig) -> None:
    """A binding a pre-r-prism projection kept after its Retire delete (state.db rolled forward before this change)
    is receipt-proven history for check_imports, never `adopted_drift`."""
    iid, _ = _kept(irig)
    db = irig.w.store._db
    stale = list(db.execute("SELECT * FROM adopted"))
    _retire(irig)
    assert flow.settle_retired(irig.be, DEV_BRIDGE, iid)
    deleted = {(c, i) for _, c, i, _, _ in stale if i not in irig.rb.dump[c]}
    assert deleted, "fixture: Retire deleted adopted originals"
    for row in stale:  # re-insert what the old projection would have left behind
        if (row[1], row[2]) in deleted:
            db.execute("INSERT OR REPLACE INTO adopted VALUES (?,?,?,?,?)", row)
    found = flow.check_imports(irig.be, DEV_BRIDGE, lambda *a: None)
    assert not [d for k, d in found if k == "adopted_drift" and d.endswith(": gone")], found


# ---------------------------------------------------------------- restore and keep, more cases
def test_a_rejournaled_receipt_projects_a_newly_verified_status_write(irig: IRig) -> None:
    """A receipt first journaled with its status modify `unknown`, then re-journaled with it `ok`:
    the binding's expected status follows the now-verified write."""
    from hue_bridge_ui.core.receipts import AdoptLeg, OpOutcome, Receipt, ReceiptOp, RecordKind
    from hue_bridge_ui.writer.journal import Journal, ReceiptStore, receipt_to_json
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    addr = Address(Class.rules, rid)
    live = dict(irig.rb.dump["rules"][rid])
    assert live["status"] == "enabled", "fixture: an enabled original"
    adopt = ReceiptOp(addr, OpKind.adopt, live, live, OpOutcome.ok, frozenset(), None,
                      AdoptLeg(live.get("owner"), iid, "enabled"))
    off = {**live, "status": "disabled"}
    mod = ReceiptOp(addr, OpKind.modify, live, off, OpOutcome.unknown, frozenset({"status"}))
    rm = Receipt("rc_m", DEV_BRIDGE, "probe", "t", "ace", (mod,), {})
    j = Journal(irig.tmp / "rejournal.jsonl")
    try:
        j.append(RecordKind.write_log, {"receipt": receipt_to_json(
            Receipt("rc_a", DEV_BRIDGE, "probe", "t", "ace", (adopt,), {}))})
        j.append(RecordKind.write_log, {"receipt": receipt_to_json(rm)})
        j.append(RecordKind.write_log, {"receipt": receipt_to_json(
            Receipt("rc_m", DEV_BRIDGE, "probe", "t", "ace", (ReceiptOp(
                addr, OpKind.modify, live, off, OpOutcome.ok, frozenset({"status"})),), {}))})
    finally:
        j.close()
    store = ReceiptStore(irig.tmp / "rejournal.db")
    try:
        store.roll_forward(Journal(irig.tmp / "rejournal.jsonl", lock=False))
        held = store.adoption(DEV_BRIDGE, Class.rules, rid)
        assert held is not None and held.adopt is not None and held.adopt.written_status == "disabled"
    finally:
        store.close()


def test_adopt_with_status_then_status_modify_in_one_plan_validates_on_the_adopted_status(irig: IRig) -> None:
    """Adopt an enabled original WITH `status: disabled`, then a status-only modify of it in the same
    plan: validation sees the status the adopt leaves (not the pre-adopt one), so the plan runs and the binding
    expects the modify's status."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    irig.w.execute(Plan(DEV_BRIDGE, "adopt-then-modify", (
        Op(OpKind.adopt, Address(Class.rules, rid), {"status": "disabled"}, import_id=iid, expect_status="enabled"),
        Op(OpKind.modify, Address(Class.rules, rid), {"status": "enabled"}, expect_tag=None))), principal="ace")
    assert irig.rb.dump["rules"][rid]["status"] == "enabled"
    held = irig.w.store.adoption(DEV_BRIDGE, Class.rules, rid)
    assert held is not None and held.adopt is not None and held.adopt.written_status == "enabled"


def test_a_partial_retirement_reports_no_drift_for_the_deleted_original(irig: IRig) -> None:
    """Retire deletes ONE eligible original while the others remain (the import stays `kept`); the
    poll reports no `adopted_drift` for the deleted one, even where its binding outlived the proven delete (a
    projection rolled forward before r-prism A kept it): the proof is not reserved for `retired` imports."""
    iid, _ = _kept(irig)
    db = irig.w.store._db
    stale = list(db.execute("SELECT * FROM adopted"))
    env = {"HUE_BRIDGE_UI_WRITABLE_BRIDGES": DEV_BRIDGE, "HUE_BRIDGE_UI_FOREIGN_DELETE_BRIDGES": DEV_BRIDGE}
    from hue_bridge_ui.cleanup import Door, Fences
    from hue_bridge_ui.core.cleanup import Predicate, confirmation, digest
    door = Door({DEV_BRIDGE: irig.w}, lambda b: "Dev", irig.tmp / "partial-lists", fences=Fences(lambda: env),
                kept=flow.kept_addresses(irig.be))
    listing = door.dry_run(DEV_BRIDGE, "ace")
    # the bundle (it links every original, so it goes first) and ONE rule; every other original stays
    eligible = [r for r in listing.rows if r.predicate is Predicate.retired_adopted]
    rows = [r for r in eligible if r.cls is Class.resourcelinks] + [r for r in eligible if r.cls is Class.rules][:1]
    assert len(rows) == 2, "fixture: the bundle and an eligible original"
    d = digest(rows)
    door.execute(listing.list_id, [f"{r.cls.value}/{r.id}" for r in rows], d, confirmation("Dev", d), "ace")
    gone = rows[1].id
    assert gone not in irig.rb.dump["rules"], "fixture: Retire deleted the original"
    assert not flow.settle_retired(irig.be, DEV_BRIDGE, iid), "fixture: the retirement is partial"
    for row in stale:  # what the old projection would have left behind for the deleted original
        if (row[1], row[2]) == ("rules", gone):
            db.execute("INSERT OR REPLACE INTO adopted VALUES (?,?,?,?,?)", row)
    found = flow.check_imports(irig.be, DEV_BRIDGE, lambda *a: None)
    assert not [x for k, x in found if k == "adopted_drift" and x.startswith(f"/rules/{gone}:")], found


def test_restore_after_a_verified_status_modify_writes_the_original_status_once(irig: IRig) -> None:
    """A disabled original adopted metadata-only, then re-enabled by a verified status modify. Restore
    releases it writing its ORIGINAL status (`disabled`) exactly once, judged against the projected binding."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rec = irig.w.store.import_record(iid)
    assert rec is not None
    rid = next(parse_id for k in rec[2]["cluster"] if k.startswith("/rules/")
               and (parse_id := k.split("/")[2]) not in set(p.enabled))
    assert irig.rb.dump["rules"][rid]["status"] == "disabled", "fixture: a disabled original"
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    _status(irig, rid, "enabled")
    sent: list[tuple[str, str, Any]] = []
    send = irig.w._session.send

    def spy(method: str, path: str, body: Any = None) -> Any:
        sent.append((method, path, body))
        return send(method, path, body)
    irig.w._session.send = spy  # type: ignore[method-assign]
    flow.restore(irig.be, DEV_BRIDGE, iid)
    assert irig.rb.dump["rules"][rid]["status"] == "disabled"
    assert [b for m, pth, b in sent if m == "PUT" and pth == f"/rules/{rid}"] == [{"status": "disabled"}]
    assert irig.w.store.adoption(DEV_BRIDGE, Class.rules, rid) is None


# ---------------------------------------------------------------- status ordering in the binding
def _status_journal(irig: IRig, name: str, writes: list[tuple[str, str, Any]], legacy: int | None = None,
                    sentinel: tuple[str, ...] = ()) -> Any:
    """Journal an adopt of an enabled original, then each `(receipt_id, status, outcome)` status modify as a
    write_log in order; return the binding a projection rolled forward from it holds. `legacy=n`: the first n writes
    are projected by a store from before the ordering tables (they are emptied), the rest after the upgrade.
    `sentinel`: receipts the older ordering scheme resolved late, left at seq -1 with the binding marked (-1, 0)."""
    from hue_bridge_ui.core.receipts import AdoptLeg, OpOutcome, Receipt, ReceiptOp, RecordKind
    from hue_bridge_ui.writer.journal import Journal, ReceiptStore, receipt_to_json
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    addr = Address(Class.rules, rid)
    live = dict(irig.rb.dump["rules"][rid])
    assert live["status"] == "enabled", "fixture: an enabled original"
    adopt = ReceiptOp(addr, OpKind.adopt, live, live, OpOutcome.ok, frozenset(), None,
                      AdoptLeg(live.get("owner"), iid, "enabled"))
    store = ReceiptStore(irig.tmp / f"{name}.db")
    try:
        j = Journal(irig.tmp / f"{name}.jsonl")
        try:
            j.append(RecordKind.write_log, {"receipt": receipt_to_json(
                Receipt("rc_a", DEV_BRIDGE, "probe", "t", "ace", (adopt,), {}))})
            for n, (rcid, st, outcome) in enumerate(writes):
                if n == legacy:  # the upgrade: a pre-upgrade db has neither ordering table filled
                    store.roll_forward(Journal(irig.tmp / f"{name}.jsonl", lock=False))
                    store._db.execute("DELETE FROM receipt_seq")
                    store._db.execute("DELETE FROM status_mark")
                    for srid in sentinel:
                        store._db.execute("INSERT INTO receipt_seq VALUES (?,?)", (srid, -1))
                    if sentinel:
                        store._db.execute("INSERT INTO status_mark VALUES (?,?,?,?,?)",
                                          (DEV_BRIDGE, Class.rules.value, rid, -1, 0))
                op = ReceiptOp(addr, OpKind.modify, live, {**live, "status": st}, outcome, frozenset({"status"}))
                j.append(RecordKind.write_log, {"receipt": receipt_to_json(
                    Receipt(rcid, DEV_BRIDGE, "probe", "t", "ace", (op,), {}))})
        finally:
            j.close()
        store.roll_forward(Journal(irig.tmp / f"{name}.jsonl", lock=False))
        return store.adoption(DEV_BRIDGE, Class.rules, rid)
    finally:
        store.close()


def test_an_older_write_verified_after_a_newer_one_never_moves_the_binding(irig: IRig) -> None:
    """Receipt A's disable journaled `unknown`, receipt B's later enable `ok`, then A re-journaled `ok`
    (no new bridge write): the binding keeps B's `enabled`, the status the rule holds."""
    from hue_bridge_ui.core.receipts import OpOutcome
    held = _status_journal(irig, "order", [("rc_A", "disabled", OpOutcome.unknown), ("rc_B", "enabled", OpOutcome.ok),
                                           ("rc_A", "disabled", OpOutcome.ok)])
    assert held is not None and held.adopt is not None and held.adopt.written_status == "enabled"


def test_a_replayed_earlier_snapshot_never_reprojects(irig: IRig) -> None:
    """A's disable `ok` then B's enable `ok`; A replayed as `unknown` then `ok` again: projected once,
    so the binding stays at B's `enabled`."""
    from hue_bridge_ui.core.receipts import OpOutcome
    held = _status_journal(irig, "replay", [("rc_A", "disabled", OpOutcome.ok), ("rc_B", "enabled", OpOutcome.ok),
                                            ("rc_A", "disabled", OpOutcome.unknown),
                                            ("rc_A", "disabled", OpOutcome.ok)])
    assert held is not None and held.adopt is not None and held.adopt.written_status == "enabled"


def test_an_upgraded_store_never_reprojects_an_already_verified_write(irig: IRig) -> None:
    """Before the ordering tables, A's disable `ok` then B's enable `ok` were projected; after the
    upgrade A is re-journaled unchanged. Already verified, so it never moves the binding off B's `enabled`."""
    from hue_bridge_ui.core.receipts import OpOutcome
    held = _status_journal(irig, "upgrade", [("rc_A", "disabled", OpOutcome.ok), ("rc_B", "enabled", OpOutcome.ok),
                                             ("rc_A", "disabled", OpOutcome.ok)], legacy=2)
    assert held is not None and held.adopt is not None and held.adopt.written_status == "enabled"


def test_restore_judges_the_release_on_the_status_the_inverse_reaches(irig: IRig) -> None:
    """Inverse: adopt an enabled original WITH `status: disabled`, modify it back to `enabled` in the same
    plan. Restore's inverse modify puts back `disabled`, so the release must write the original `enabled` (the
    binding's `enabled` is not the status the release sees)."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    irig.w.execute(Plan(DEV_BRIDGE, "adopt-then-modify", (
        Op(OpKind.adopt, Address(Class.rules, rid), {"status": "disabled"}, import_id=iid, expect_status="enabled"),
        Op(OpKind.modify, Address(Class.rules, rid), {"status": "enabled"}, expect_tag=None))), principal="ace")
    sent: list[tuple[str, str, Any]] = []
    send = irig.w._session.send

    def spy(method: str, path: str, body: Any = None) -> Any:
        sent.append((method, path, body))
        return send(method, path, body)
    irig.w._session.send = spy  # type: ignore[method-assign]
    flow.restore(irig.be, DEV_BRIDGE, iid)
    assert irig.rb.dump["rules"][rid]["status"] == "enabled"
    puts = [b for m, pth, b in sent if m == "PUT" and pth == f"/rules/{rid}"]
    assert puts and puts[-1] == {"status": "enabled"}, puts
    assert irig.w.store.adoption(DEV_BRIDGE, Class.rules, rid) is None


# ---------------------------------------------------------------- upgraded stores: legacy writes
def test_an_upgraded_store_orders_a_late_legacy_write_behind_a_newer_verified_one(irig: IRig) -> None:
    """Before the ordering tables, A's disable journaled `unknown`, B's later enable `ok` (projected);
    after the upgrade A is re-journaled `ok`. The upgrade rebuilds the ordering from the journal, so A ranks before
    B and the binding keeps B's `enabled`."""
    from hue_bridge_ui.core.receipts import OpOutcome
    held = _status_journal(irig, "upgrade_unknown", [("rc_A", "disabled", OpOutcome.unknown),
                                                     ("rc_B", "enabled", OpOutcome.ok),
                                                     ("rc_A", "disabled", OpOutcome.ok)], legacy=2)
    assert held is not None and held.adopt is not None and held.adopt.written_status == "enabled"


def test_a_forced_restore_releases_on_the_live_status(irig: IRig) -> None:
    """Trial adopts an enabled rule disabled, a verified status modify enables it (binding `enabled`),
    then it is disabled externally. A forced Restore judges the release on the LIVE `disabled`, so it writes the
    original `enabled` back, and the import is restored."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    _status(irig, rid, "enabled")
    irig.rb.dump["rules"][rid]["status"] = "disabled"  # external
    flow.restore(irig.be, DEV_BRIDGE, iid, force=True)
    assert irig.rb.dump["rules"][rid]["status"] == "enabled"
    rec = irig.w.store.import_record(iid)
    assert rec is not None and rec[1] == "restored"
    assert irig.w.store.adoption(DEV_BRIDGE, Class.rules, rid) is None


# ---------------------------------------------------------------- upgraded stores: legacy sentinel marks
def test_an_upgraded_store_rebuilds_a_legacy_sentinel_mark(irig: IRig) -> None:
    """Legacy A (disabled, unknown) and B (enabled, unknown); B resolved `ok` by the
    older scheme, leaving B at seq -1 and the binding marked (-1, 0). After the upgrade A resolves `ok`: the rebuild
    re-ranks every mark from the journal, so A stays behind B and the binding keeps `enabled`."""
    from hue_bridge_ui.core.receipts import OpOutcome
    held = _status_journal(irig, "upgrade_sentinel", [("rc_A", "disabled", OpOutcome.unknown),
                                                      ("rc_B", "enabled", OpOutcome.unknown),
                                                      ("rc_B", "enabled", OpOutcome.ok),
                                                      ("rc_A", "disabled", OpOutcome.ok)], legacy=3, sentinel=("rc_B",))
    assert held is not None and held.adopt is not None and held.adopt.written_status == "enabled"


@pytest.mark.parametrize("complete_order", [True, False])
@pytest.mark.parametrize("verified_writes", [True, False])
def test_legacy_rebuild_pairs_the_status_with_its_mark(irig: IRig, verified_writes: bool,
                                                       complete_order: bool) -> None:
    """The sentinel scheme let an older enable win; rebuild both value and order before Restore."""
    from hue_bridge_ui.writer.journal import Journal

    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    rid = p.enabled[0]
    if verified_writes:
        _status(irig, rid, "enabled")
        newest = _status(irig, rid, "disabled")
        expected_mark = irig.w.store._db.execute(
            "SELECT seq FROM receipt_seq WHERE receipt_id=?", (newest.receipt_id,)).fetchone()
        assert expected_mark is not None
        mark = (expected_mark[0], 0)
    else:
        mark = irig.w.store._db.execute(
            "SELECT seq, op FROM status_mark WHERE bridge_id=? AND cls=? AND id=?",
            (DEV_BRIDGE, Class.rules.value, rid)).fetchone()
    db = irig.w.store._db
    key = (DEV_BRIDGE, Class.rules.value, rid)
    # Reproduce persisted older-scheme state: the older verified enable won the equal (-1, 0) ranks.
    db.execute("INSERT OR REPLACE INTO adopted_status VALUES (?,?,?,?)", (*key, "enabled"))
    if not complete_order:
        db.execute("UPDATE receipt_seq SET seq=-1")
        db.execute("UPDATE status_mark SET seq=-1 WHERE bridge_id=? AND cls=? AND id=?", key)
    # Model an upgrade from a version without the paired-repair migration marker.
    if db.execute("SELECT 1 FROM sqlite_master WHERE name='projection_migrations'").fetchone():
        db.execute("DELETE FROM projection_migrations")
    if complete_order:
        import sqlite3

        for table in ("status_mark", "projection_migrations"):
            db.execute(f"CREATE TEMP TRIGGER interrupt_repair AFTER INSERT ON {table} "
                       "BEGIN SELECT RAISE(ABORT, 'interrupted repair'); END")
            try:
                with pytest.raises(sqlite3.IntegrityError, match="interrupted repair"):
                    irig.w.store.roll_forward(Journal(irig.tmp / "j" / "j.jsonl", lock=False))
            finally:
                db.execute("DROP TRIGGER interrupt_repair")
            assert db.execute("SELECT * FROM projection_migrations").fetchall() == []
            assert db.execute("SELECT status FROM adopted_status WHERE bridge_id=? AND cls=? AND id=?",
                              key).fetchone() == ("enabled",)
            assert db.execute("SELECT seq, op FROM status_mark WHERE bridge_id=? AND cls=? AND id=?",
                              key).fetchone() == mark
    irig.w.store.roll_forward(Journal(irig.tmp / "j" / "j.jsonl", lock=False))
    held = irig.w.store.adoption(DEV_BRIDGE, Class.rules, rid)
    assert held is not None and held.adopt is not None and held.adopt.written_status == "disabled"
    assert db.execute("SELECT seq, op FROM status_mark WHERE bridge_id=? AND cls=? AND id=?", key).fetchone() == mark
    from hue_bridge_ui.writer.journal import ReceiptStore

    reopened = ReceiptStore(irig.w.store.db_path)
    statements: list[str] = []
    try:
        reopened._db.set_trace_callback(statements.append)
        reopened.roll_forward(Journal(irig.tmp / "j" / "j.jsonl", lock=False))
        assert reopened._db.execute("SELECT name FROM projection_migrations").fetchall() == [
            ("adopted_status_pair_v1",)]
        assert reopened.adoption(DEV_BRIDGE, Class.rules, rid) == held
        assert reopened._db.execute("SELECT seq, op FROM status_mark WHERE bridge_id=? AND cls=? AND id=?",
                                    key).fetchone() == mark
        assert not any(s.startswith(("INSERT", "UPDATE", "DELETE")) for s in statements), statements
    finally:
        reopened.close()
    # A second catch-up must preserve the repaired pair, not just fix the first read.
    irig.w.store.roll_forward(Journal(irig.tmp / "j" / "j.jsonl", lock=False))
    flow.restore(irig.be, DEV_BRIDGE, iid)
    assert irig.rb.dump["rules"][rid]["status"] == "enabled"
    rec = irig.w.store.import_record(iid)
    assert rec is not None and rec[1] == "restored"
    assert irig.w.store.adoption(DEV_BRIDGE, Class.rules, rid) is None


@pytest.mark.parametrize("writes", [
    [("rc_A", "disabled", "ok"), ("rc_A", "disabled", "unknown")],
    [("rc_A", "disabled", "unknown"), ("rc_B", "enabled", "ok"), ("rc_A", "disabled", "ok")],
    [("rc_A", "disabled", "ok"), ("rc_B", "enabled", "ok"),
     ("rc_A", "disabled", "unknown"), ("rc_A", "disabled", "ok")],
])
def test_rebuild_matches_incremental_status_projection(irig: IRig, writes: list[tuple[str, str, str]]) -> None:
    """A verified write survives a later unknown snapshot, including migration and Restore."""
    from hue_bridge_ui.core.receipts import AdoptLeg, OpOutcome, Receipt, ReceiptOp, RecordKind
    from hue_bridge_ui.writer.journal import receipt_to_json

    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    resource = irig.be.view(DEV_BRIDGE).get(Address(Class.rules, rid))
    assert resource is not None
    live = dict(resource.body)
    adopt = ReceiptOp(Address(Class.rules, rid), OpKind.adopt, live, live, OpOutcome.ok, frozenset(), None,
                      AdoptLeg(live.get("owner"), iid, "enabled"))
    journal = irig.w.journal
    store = irig.w.store
    store.apply(journal.append(RecordKind.write_log, {"receipt": receipt_to_json(
        Receipt("rc_a", DEV_BRIDGE, "probe", "t", "ace", (adopt,), {}))}))
    for rcid, status, outcome in writes:
        op = ReceiptOp(Address(Class.rules, rid), OpKind.modify, live, {**live, "status": status},
                       OpOutcome(outcome), frozenset({"status"}))
        store.apply(journal.append(RecordKind.write_log, {"receipt": receipt_to_json(
            Receipt(rcid, DEV_BRIDGE, "probe", "t", "ace", (op,), {}))}))
    expected = store.adoption(DEV_BRIDGE, Class.rules, rid)
    assert expected is not None and expected.adopt is not None
    # The first fixture is the finding's rc_a / rc_A / replayed-unknown reproduction.
    assert expected.adopt.written_status == ("disabled" if len(writes) == 2 else "enabled")
    tables = ("receipts", "created", "adopted", "adopted_status", "receipt_seq", "status_mark", "imports", "journal_head")
    before = {t: sorted(store._db.execute(f"SELECT * FROM {t}").fetchall()) for t in tables}
    store._db.execute("DELETE FROM projection_migrations")
    store.roll_forward(journal)
    assert store.adoption(DEV_BRIDGE, Class.rules, rid) == expected
    assert {t: sorted(store._db.execute(f"SELECT * FROM {t}").fetchall()) for t in tables} == before
    irig.rb.dump["rules"][rid]["status"] = expected.adopt.written_status
    flow.restore(irig.be, DEV_BRIDGE, iid)
    assert irig.rb.dump["rules"][rid]["status"] == "enabled"
    assert store.adoption(DEV_BRIDGE, Class.rules, rid) is None


def test_a_forced_restore_always_writes_the_original_status(irig: IRig) -> None:
    """c-e225d26b01c980a7: the original enabled rule is adopted disabled, re-enabled externally, then forced Restore.
    Another app disables it after the inverse is planned: the forced release carries `status: enabled` anyway, so
    the rule ends at its original status and the import is restored."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    flow.start_trial(irig.be, DEV_BRIDGE, iid)
    irig.rb.dump["rules"][rid]["status"] = "enabled"  # external re-enable: status drift
    inverse = irig.w.inverse

    def racing(*a: Any, **k: Any) -> Any:
        plan = inverse(*a, **k)
        irig.rb.dump["rules"][rid]["status"] = "disabled"  # another app, before execution
        return plan
    irig.w.inverse = racing  # type: ignore[method-assign]
    flow.restore(irig.be, DEV_BRIDGE, iid, force=True)
    assert irig.rb.dump["rules"][rid]["status"] == "enabled"
    rec = irig.w.store.import_record(iid)
    assert rec is not None and rec[1] == "restored"
    assert irig.w.store.adoption(DEV_BRIDGE, Class.rules, rid) is None
