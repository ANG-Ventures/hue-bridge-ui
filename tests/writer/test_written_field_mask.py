"""The written-field mask done completely, and
settle/recovery never claiming what it did not do. One test per finding key, each reproducing the
finding's text."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.bridge.client import BridgeError
from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpKind, OpOutcome
from hue_bridge_ui.writer.errors import Code, WriteFailed, WriteRefused
from hue_bridge_ui.writer.writer import Op, Plan, light_signature, light_state_mismatch, restore_state
from tests.conftest import live_tag
from tests.writer.conftest import WRig

B = "EC5EEDFFFEAF55DC"
LIGHT = "8"
L8 = Address(Class.lights, LIGHT, ("state",))
G82 = Address(Class.groups, "82", ("action",))


def dc(r: WRig) -> DirectControl:
    return DirectControl({B: r.w}, principal="ace")


def _light(r: WRig, lid: str = LIGHT) -> dict[str, Any]:
    return r.fb.dump["lights"][lid]["state"]


def _on_at(r: WRig, bri: int) -> None:
    r.w.execute(Plan(B, "setup", (Op(OpKind.modify, L8, {"on": True, "bri": bri, "xy": [0.3, 0.3],
                                                         "transitiontime": 0}, expect_tag=None),)), principal="ace")


# ---- pre-flight checks the UNION of every op's mask on a light ----------------

@pytest.mark.parametrize("second", ["light", "group"])
def test_preflight_checks_every_ops_fields_not_only_the_last(wrig: WRig, second: str) -> None:
    """Repro: one receipt writes light 8's colour, then its bri (directly, or via group 82); another
    client changes the colour; the inverse would put the colour back, so revert must refuse."""
    _on_at(wrig, 100)
    later = Op(OpKind.modify, L8 if second == "light" else G82, {"bri": 50}, expect_tag=None)
    r = wrig.w.execute(Plan(B, "two", (Op(OpKind.modify, L8, {"xy": [0.5, 0.41]}, expect_tag=None), later)), principal="ace")
    assert [o.outcome for o in r.ops] == [OpOutcome.ok, OpOutcome.ok]
    _light(wrig)["xy"] = [0.2, 0.2]  # someone else, after us
    assert any(d == (f"/lights/{LIGHT}", ["state.xy"]) for d in wrig.w.preflight(r)), wrig.w.preflight(r)
    with pytest.raises(WriteRefused):
        wrig.w.revert(r.receipt_id, principal="ace")
    assert _light(wrig)["xy"] == [0.2, 0.2]


# ---- a masked restore always carries `on` from the pre-image -------------------

def test_masked_restore_carries_on_from_the_pre_image() -> None:
    pre = {"on": False, "bri": 10, "colormode": "xy", "xy": [0.3, 0.3], "ct": 300}
    body = restore_state(pre, frozenset({"state.bri"}))
    assert body.get("on") is False and body["bri"] == 10 and "xy" not in body


def test_bri_revert_of_a_light_another_client_turned_off_does_not_turn_it_on(wrig: WRig) -> None:
    """Repro: write bri; another client turns the light off; reverting the bri write must not turn
    it on (pre-flight compares `on`, the inverse carries it)."""
    _on_at(wrig, 100)
    r = dc(wrig).set_light(B, LIGHT, bri=50)
    _light(wrig)["on"] = False  # someone else
    assert any(d == (f"/lights/{LIGHT}", ["state.on"]) for d in wrig.w.preflight(r)), wrig.w.preflight(r)
    with pytest.raises(WriteRefused):
        wrig.w.revert(r.receipt_id, principal="ace")
    assert _light(wrig)["on"] is False


# ---- a recall's mask is the scene's lights -----------------------

def test_recall_inverse_and_preflight_stay_inside_the_scenes_lights(wrig: WRig) -> None:
    """Repro: a LightScene of light 8 only, recalled on group 89 (lights 16, 17, 10, 8); another
    client changes light 10. The recall never touched light 10: revert neither refuses for it nor
    writes it."""
    group = "89"
    members = [str(x) for x in wrig.fb.dump["groups"][group]["lights"]]
    assert LIGHT in members and len(members) > 1
    other = next(m for m in members if m != LIGHT)
    _on_at(wrig, 100)
    pre8 = light_signature(_light(wrig))
    c = dc(wrig)
    sid = c.create_scene(B, "only 8", [LIGHT], {LIGHT: {"on": True, "bri": 33, "xy": [0.5, 0.41]}}).ops[0].addr.id
    r = c.recall_scene(B, group, sid)
    op = r.ops[0]
    assert op.outcome is OpOutcome.ok
    assert op.written is not None and {w.split(".")[1] for w in op.written} == {LIGHT}
    _light(wrig, other).update({"on": True, "bri": 200})  # someone else, on a light the scene does not cover
    assert wrig.w.preflight(r) == []
    n = len(wrig.fb.writes)
    wrig.w.revert(r.receipt_id, principal="ace")
    assert [w[1] for w in wrig.fb.writes[n:]] == [f"/lights/{LIGHT}/state"]
    assert light_signature(_light(wrig)) == pre8
    assert _light(wrig, other)["on"] is True and _light(wrig, other)["bri"] == 200


# ---- relative writes are refused at the write boundary ----------

@pytest.mark.parametrize("key,val", [("bri_inc", 10), ("ct_inc", 5), ("hue_inc", 100), ("sat_inc", 5),
                                     ("xy_inc", [0.01, 0.01])])
@pytest.mark.parametrize("target", ["light", "group"])
def test_relative_writes_are_refused_before_anything_is_sent(wrig: WRig, key: str, val: Any, target: str) -> None:
    _on_at(wrig, 100)
    n = len(wrig.fb.writes)
    with pytest.raises(WriteRefused) as e:
        wrig.w.execute(Plan(B, "inc", (Op(OpKind.modify, L8 if target == "light" else G82, {key: val}, expect_tag=None),)),
                       principal="ace")
    assert e.value.reason == "relative_write"
    assert len(wrig.fb.writes) == n


def test_a_relative_attribute_is_never_verified_by_being_skipped() -> None:
    assert light_state_mismatch({"on": True, "bri": 100}, {"bri_inc": 10}) == ["bri_inc"]


# ---- after a lost/rejected PUT, a change to another value is not ours ----------

def test_lost_put_with_someone_elses_change_is_unknown_not_ok(wrig: WRig) -> None:
    """Repro: PUT bri=100, response lost, the bridge did NOT apply it, another client set bri=200
    meanwhile. The receipt must not claim bri=200 as ours (revert would put 30 back over it)."""
    _on_at(wrig, 30)
    orig = wrig.w._session.send

    def send(m: str, path: str, body: Any = None) -> Any:
        if m == "PUT" and path == f"/lights/{LIGHT}/state":
            wrig.w._session.send = orig  # type: ignore[method-assign]
            _light(wrig)["bri"] = 200  # someone else
            raise BridgeError(f"{B}: ReadTimeout on {m} {path}")
        return orig(m, path, body)
    wrig.w._session.send = send  # type: ignore[method-assign]
    with pytest.raises(WriteFailed) as e:
        dc(wrig).set_light(B, LIGHT, bri=100)
    r = wrig.w.store.get(e.value.receipt_id)
    assert r is not None and [o.outcome for o in r.ops] == [OpOutcome.unknown]
    with pytest.raises(WriteRefused):
        wrig.w.revert(r.receipt_id, principal="ace")
    assert _light(wrig)["bri"] == 200


def test_rejected_put_claims_only_what_the_envelope_accepted(wrig: WRig) -> None:
    """Rejected {on, bri}: the bridge accepted `on`, rejected `bri`, and another client moved bri.
    The receipt claims `on` only; the inverse never touches bri."""
    wrig.w.execute(Plan(B, "off", (Op(OpKind.modify, L8, {"on": False}, expect_tag=None),)), principal="ace")
    fb = wrig.fb

    def hook(m: str, p: str, b: Any) -> Any:
        if m != "PUT" or p != f"/lights/{LIGHT}/state":
            return None
        fb.reject_next = None
        _light(wrig)["on"] = True
        _light(wrig)["bri"] = 200  # someone else
        return [{"success": {f"/lights/{LIGHT}/state/on": True}},
                {"error": {"type": 7, "address": f"/lights/{LIGHT}/state/bri", "description": "invalid value"}}]
    fb.reject_next = hook
    with pytest.raises(WriteFailed) as e:
        wrig.w.execute(Plan(B, "rej", (Op(OpKind.modify, L8, {"on": True, "bri": 999}, expect_tag=None),)), principal="ace")
    r = wrig.w.store.get(e.value.receipt_id)
    assert r is not None and [o.outcome for o in r.ops] == [OpOutcome.ok]
    assert r.ops[0].written == frozenset({"state.on"})
    inv = wrig.w.inverse(r)
    assert [o.body for o in inv.ops] == [{"on": False, "transitiontime": 0}]


# ---- a lost-response create stays unresolved and is claimed when it lands -------

_MEM = {"name": "r5", "type": "CLIPGenericStatus", "modelid": "HUE_BRIDGE_UI", "swversion": "1.0",
        "uniqueid": "r5-mem", "manufacturername": "hue_bridge_ui", "state": {"status": 0}}


def _mem_sensors(r: WRig) -> set[str]:
    return {k for k, v in r.fb.dump["sensors"].items() if v.get("uniqueid") == "r5-mem"}


def test_lost_create_that_lands_later_is_found_by_tag_and_reverts(wrig: WRig) -> None:
    """Repro: POST times out before the bridge applied it (the immediate look finds nothing), then
    the POST lands. The next reconcile finds it by its tag; revert deletes it."""
    orig = wrig.w._session.send
    held: list[tuple[str, str, Any]] = []

    def send(m: str, path: str, body: Any = None) -> Any:
        if m == "POST":
            wrig.w._session.send = orig  # type: ignore[method-assign]
            held.append((m, path, body))
            raise BridgeError(f"{B}: ReadTimeout on {m} {path}")
        return orig(m, path, body)
    wrig.w._session.send = send  # type: ignore[method-assign]
    with pytest.raises(WriteFailed) as e:
        wrig.w.execute(Plan(B, "lost", (Op(OpKind.create, Address(Class.sensors, "$ref:m"), _MEM),)), principal="ace")
    r = wrig.w.store.get(e.value.receipt_id)
    assert r is not None and [(o.kind, o.outcome) for o in r.ops] == [(OpKind.create, OpOutcome.unknown)]
    assert r.ops[0].tag is not None
    assert _mem_sensors(wrig) == set()
    orig(*held[0])  # the POST lands after the look
    assert len(_mem_sensors(wrig)) == 1
    found = wrig.w.resolve_unknown()
    assert [x.receipt_id for x in found] == [r.receipt_id]
    r2 = wrig.w.store.get(r.receipt_id)
    assert r2 is not None and r2.ops[0].outcome is OpOutcome.ok and r2.ops[0].addr.id in _mem_sensors(wrig)
    wrig.w.revert(r.receipt_id, principal="ace")
    assert _mem_sensors(wrig) == set()


def test_reopen_reconcile_claims_a_lost_create_that_landed(wrig: WRig) -> None:
    orig = wrig.w._session.send
    held: list[tuple[str, str, Any]] = []

    def send(m: str, path: str, body: Any = None) -> Any:
        if m == "POST":
            wrig.w._session.send = orig  # type: ignore[method-assign]
            held.append((m, path, body))
            raise BridgeError(f"{B}: ReadTimeout on {m} {path}")
        return orig(m, path, body)
    wrig.w._session.send = send  # type: ignore[method-assign]
    with pytest.raises(WriteFailed) as e:
        wrig.w.execute(Plan(B, "lost", (Op(OpKind.create, Address(Class.sensors, "$ref:m"), _MEM),)), principal="ace")
    orig(*held[0])
    wrig.w.close()
    wrig.w = wrig.writer()  # reopen: reconcile runs
    assert [x.receipt_id for x in wrig.w.recovered] == [e.value.receipt_id]
    r = wrig.w.store.get(e.value.receipt_id)
    assert r is not None and r.ops[0].outcome is OpOutcome.ok


# ---- an acked create whose readback failed stays recoverable -------------------

def test_acked_create_with_failed_readback_is_unknown_then_claimed_and_reverted(wrig: WRig) -> None:
    real = wrig.w._pre_image
    calls = {"n": 0}

    def flaky(addr: Address) -> Any:
        if addr.cls is Class.sensors and calls["n"] == 0:
            calls["n"] += 1
            raise BridgeError(f"{B}: ReadTimeout on GET sensors/{addr.id}")
        return real(addr)
    wrig.w._pre_image = flaky  # type: ignore[method-assign]
    with pytest.raises(WriteFailed) as e:
        wrig.w.execute(Plan(B, "acked", (Op(OpKind.create, Address(Class.sensors, "$ref:m"), _MEM),)), principal="ace")
    wrig.w._pre_image = real  # type: ignore[method-assign]
    r = wrig.w.store.get(e.value.receipt_id)
    assert r is not None and r.ops[0].outcome is OpOutcome.unknown and r.ops[0].tag is not None
    assert len(_mem_sensors(wrig)) == 1
    wrig.w.revert(r.receipt_id, principal="ace")  # claims it first, then deletes it
    assert _mem_sensors(wrig) == set()


# ---- the fake deletes lightstates only for scenes -----------------------------

def test_fakebridge_delete_of_a_non_scene_keeps_a_scene_lightstates_with_the_same_id(wrig: WRig) -> None:
    """Repro: delete sensor N through the writer while a scene's lightstates are keyed N in the fake.
    A real bridge keeps the scene's lightstates; the fake must too."""
    fb = wrig.fb
    sid = wrig.w.execute(Plan(B, "mk", (Op(OpKind.create, Address(Class.sensors, "$ref:m"), _MEM),)),
                         principal="ace").ops[0].addr.id
    fb.lightstates[sid] = {LIGHT: {"on": True, "bri": 7}}  # a scene whose id equals the sensor's
    wrig.w.execute(Plan(B, "rm", (Op(OpKind.delete, Address(Class.sensors, sid), expect_tag=live_tag(fb, Class.sensors, sid)),)), principal="ace",
                   confirm=f"delete /sensors/{sid}")
    assert sid not in fb.dump["sensors"]
    assert fb.lightstates.get(sid) == {LIGHT: {"on": True, "bri": 7}}


# ---- the live gate refuses to run unless group 82 is exactly {light 8} ---------

@pytest.mark.parametrize("members,ok", [(["8"], True), (["8", "10"], False), (["10"], False), ([], False)])
def test_e2e_group_scope_must_be_exactly_the_test_light(members: list[str], ok: bool) -> None:
    from tests.e2e.rig import group_scope_error
    err = group_scope_error("82", members, LIGHT)
    assert (err is None) is ok, err


# ---- a failed projection apply is never skipped by a later record -------------

def test_failed_projection_apply_is_caught_up_not_skipped(wrig: WRig, tmp_path: Path) -> None:
    """Repro: the apply of plan A's write_log fails (transient sqlite error) after the journal holds
    it; plan B's records follow. A's receipt must still reach state.db, and the projection must
    equal one rebuilt from the journal alone."""
    import sqlite3

    from hue_bridge_ui.core.receipts import RecordKind
    from hue_bridge_ui.writer.journal import Journal, ReceiptStore
    store = wrig.w.store
    real = store._apply
    armed = {"on": True}

    def flaky(rec: Any) -> None:
        if armed["on"] and rec.kind is RecordKind.write_log:
            armed["on"] = False
            raise sqlite3.OperationalError("disk I/O error")
        real(rec)
    store._apply = flaky  # type: ignore[method-assign]
    c = dc(wrig)
    with pytest.raises(sqlite3.OperationalError):
        c.create_scene(B, "proj", [LIGHT], {LIGHT: {"on": True, "bri": 40}})
    rec_a = [r for r in Journal(wrig.tmp / "journal" / "j.jsonl").records() if r.kind is RecordKind.write_log][-1]
    rid_a = rec_a.payload["receipt"]["receipt_id"]
    assert store.get(rid_a) is None  # the failed apply
    c.set_light(B, LIGHT, on=True, bri=60)  # plan B moves the journal on
    assert store.get(rid_a) is not None, "record A was skipped for good"
    fresh = ReceiptStore(tmp_path / "rebuilt.db")
    fresh.roll_forward(Journal(wrig.tmp / "journal" / "j.jsonl"))
    assert fresh.all_rows() == store.all_rows() and fresh.created_rows() == store.created_rows()
    assert fresh.head == store.head


def test_store_apply_refuses_a_record_that_is_not_the_next(wrig: WRig) -> None:
    from hue_bridge_ui.core.receipts import ChainError, RecordKind
    from hue_bridge_ui.writer.journal import Journal
    j = Journal(wrig.tmp / "other" / "j.jsonl")
    a = j.append(RecordKind.intent, {"receipt_id": "x", "op": 0})
    b = j.append(RecordKind.intent, {"receipt_id": "x", "op": 1})
    from hue_bridge_ui.writer.journal import ReceiptStore
    st = ReceiptStore(wrig.tmp / "other.db")
    with pytest.raises(ChainError):
        st.apply(b)  # a gap: a was never applied
    st.apply(a)
    st.apply(b)
    assert st.head == (b.seq, b.hash)


# ---- an unreadable / empty recall scene never yields an empty mask -------------

def test_recall_of_a_scene_with_no_readable_lightstates_is_not_recorded_ok_with_nothing_to_revert(
        wrig: WRig) -> None:
    """Repro: a recall whose scene read returns no lightstates (the fake's baseline scenes; or a
    scene deleted between validation and write) while the recall still changes the lights."""
    _on_at(wrig, 100)
    fb = wrig.fb
    sid = next(s for s, b in fb.dump["scenes"].items() if LIGHT in b.get("lights", []) and s not in fb.lightstates)
    grp = next(g for g, b in fb.dump["groups"].items() if set(fb.dump["scenes"][sid]["lights"]) <= set(b["lights"]))
    _light(wrig)["on"] = False
    r = dc(wrig).recall_scene(B, grp, sid)
    op = r.ops[0]
    assert _light(wrig)["on"] is True  # the recall did change the light
    assert op.written != frozenset()
    if op.outcome is OpOutcome.ok:
        assert any(o.addr == L8 for o in wrig.w.inverse(r).ops)
    else:
        assert op.outcome is OpOutcome.lost_race
