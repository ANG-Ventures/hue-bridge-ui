"""The v2 write path on the fake bridge: the four writes, the
refusals, the host-ops journal as the only record, and the v1 journal untouched."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpKind, OpOutcome
from hue_bridge_ui.stream.journal import HOST_OPS_FILE, HostKind, pending_config_plans
from hue_bridge_ui.writer.allowlist import Allowlist
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteFailed, WriteRefused
from hue_bridge_ui.writer.v2 import CFG, V2Writer
from hue_bridge_ui.writer.writer import Op, Plan
from tests.writer.conftest import WRig

B = DEV_BRIDGE


@dataclass
class V2Rig:
    rig: WRig
    v2: V2Writer


@pytest.fixture
def v2rig(wrig: WRig) -> Iterator[V2Rig]:
    v = V2Writer.open(wrig.w, wrig.tmp / "journal", wrig.tmp / "state.db")
    try:
        yield V2Rig(wrig, v)
    finally:
        v.close()


def _create(*lights: str, name: str = "Hue Bridge UI fx") -> Plan:
    from tests.fakebridge import FakeBridge
    body = {"type": "entertainment_configuration", "metadata": {"name": name}, "configuration_type": "other",
            "light_services": [{"rid": FakeBridge.light_rid(x), "rtype": "light"} for x in lights]}
    return Plan(B, "fx:cfg", (Op(OpKind.create, Address(CFG, "$ref:cfg"), body),))


def _host_kinds(r: V2Rig) -> list[str]:
    return [rec.kind.value for rec in r.v2.journal.records()]


def test_create_start_stop_delete_journaled_in_host_ops_only(v2rig: V2Rig) -> None:
    r, fb = v2rig, v2rig.rig.fb
    rc = r.v2.execute(_create("8", "23", "24"), principal="ace")
    (op,) = rc.ops
    assert op.outcome is OpOutcome.ok and op.tag is not None
    cid = op.addr.id
    assert fb.v2_configs[cid]["metadata"]["name"].endswith(op.tag)
    # ours by receipt + tag; its v1 mirror group too
    assert r.v2.store.lookup(B, CFG, cid) is not None
    gid = fb.v2_configs[cid]["id_v1"].rsplit("/", 1)[1]
    assert fb.dump["groups"][gid]["type"] == "Entertainment"
    for action, status in (("start", "active"), ("stop", "inactive")):
        rc2 = r.v2.execute(Plan(B, "fx:act", (Op(OpKind.modify, Address(CFG, cid), {"action": action},
                                                 expect_tag=op.tag),)), principal="system:probe")
        assert rc2.ops[0].outcome is OpOutcome.ok and fb.v2_configs[cid]["status"] == status
    r.v2.execute(Plan(B, "fx:gc", (Op(OpKind.delete, Address(CFG, cid), expect_tag=op.tag),)), principal="ace",
                 confirm=f"delete /clip/v2/resource/entertainment_configuration/{cid}")
    assert cid not in fb.v2_configs and gid not in fb.dump["groups"]
    assert r.v2.store.lookup(B, CFG, cid) is None
    # a create journals its intent, then the acknowledged id (a second intent record), then the receipt
    assert _host_kinds(r) == ["config_intent", "config_intent", "config_receipt"] + ["config_intent", "config_receipt"] * 3
    # the v0.1 journal never saw a v2 write
    assert not (r.rig.tmp / "journal" / "j.jsonl").exists() or \
        "entertainment" not in (r.rig.tmp / "journal" / "j.jsonl").read_text()
    assert (r.rig.tmp / "journal" / HOST_OPS_FILE).exists()


def test_delete_ack_does_not_replace_readback(v2rig: V2Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    from hue_bridge_ui.writer.errors import WriteUnverified

    op = v2rig.v2.execute(_create("8"), principal="ace").ops[0]
    send = v2rig.rig.w._session.send_v2

    def ack_without_delete(method: str, path: str, body: Any) -> Any:
        if method == "DELETE":
            return {"errors": [], "data": [{"rid": op.addr.id, "rtype": CFG.value}]}
        return send(method, path, body)

    monkeypatch.setattr(v2rig.rig.w._session, "send_v2", ack_without_delete)
    with pytest.raises(WriteUnverified):
        v2rig.v2.execute(Plan(B, "fx:gc", (Op(OpKind.delete, op.addr, expect_tag=op.tag),)), principal="ace",
                         confirm=f"delete /clip/v2/resource/entertainment_configuration/{op.addr.id}")
    assert v2rig.v2.store.lookup(B, CFG, op.addr.id) is not None


def test_foreign_configuration_every_write_refused(v2rig: V2Rig) -> None:
    fb = v2rig.rig.fb
    fb.v2_configs["0d521b23-f55a-47cd-bf66-0de09f8318fb"] = {
        "id": "0d521b23-f55a-47cd-bf66-0de09f8318fb", "type": "entertainment_configuration", "id_v1": "/groups/200",
        "status": "inactive", "metadata": {"name": "Living Room TV"}, "light_services": [], "channels": []}
    a = Address(CFG, "0d521b23-f55a-47cd-bf66-0de09f8318fb")
    for op in (Op(OpKind.modify, a, {"action": "start"}, expect_tag=None),
               Op(OpKind.modify, a, {"metadata": {"name": "x"}}, expect_tag=None),
               Op(OpKind.delete, a, expect_tag=None)):
        with pytest.raises(WriteRefused) as e:
            v2rig.v2.execute(Plan(B, "bad", (op,)), principal="ace",
                             confirm="delete /clip/v2/resource/entertainment_configuration/" + a.id)
        assert e.value.code.value == "OWNERSHIP" and e.value.reason.startswith("foreign_")
    assert fb.v2_writes == []


def test_v1_group_mirror_of_a_foreign_configuration_refuses_v1_writes(wrig: WRig) -> None:
    """Grounded: before v2 configurations were classed, `groups/200/action` on the Middle baseline was permitted (shared_unowned)."""
    assert wrig.fb.dump["groups"]["200"]["type"] == "Entertainment"
    with pytest.raises(WriteRefused) as e:
        wrig.w.execute(Plan(B, "bad", (Op(OpKind.modify, Address(Class.groups, "200", ("action",)), {"on": True},
                                          expect_tag=None),)), principal="ace")
    assert e.value.code.value == "OWNERSHIP"


@pytest.mark.parametrize("body,reason", [
    ({"action": "pause"}, "v2_body"),
    ({"action": "start", "metadata": {"name": "x"}}, "v2_body"),
    ({"stream_proxy": {"mode": "manual"}}, "v2_body"),
])
def test_v2_body_allowlist(v2rig: V2Rig, body: dict[str, Any], reason: str) -> None:
    rc = v2rig.v2.execute(_create("8"), principal="ace")
    op = rc.ops[0]
    with pytest.raises(WriteRefused, match=reason):
        v2rig.v2.execute(Plan(B, "bad", (Op(OpKind.modify, op.addr, body, expect_tag=op.tag),)), principal="ace")


def test_non_streamable_member_refused(v2rig: V2Rig) -> None:
    with pytest.raises(WriteRefused, match="light_not_streamable"):
        v2rig.v2.execute(_create("1"), principal="ace")  # Middle light 1: On/Off plug
    assert v2rig.rig.fb.v2_writes == []


def test_effects_allowlist_refuses_before_any_read(wrig: WRig) -> None:
    wrig.w.allowlist = Allowlist(frozenset({B}), frozenset({B}), frozenset())  # type: ignore[misc]
    v = V2Writer.open(wrig.w, wrig.tmp / "journal", wrig.tmp / "state.db")
    try:
        with pytest.raises(WriteRefused, match="effects_bridges is empty"):
            v.execute(_create("8"), principal="ace")
    finally:
        v.close()
    assert wrig.fb.v2_writes == []


def test_delete_needs_typed_confirmation(v2rig: V2Rig) -> None:
    op = v2rig.v2.execute(_create("8"), principal="ace").ops[0]
    with pytest.raises(WriteRefused, match="delete_needs_typed_confirmation"):
        v2rig.v2.execute(Plan(B, "gc", (Op(OpKind.delete, op.addr, expect_tag=op.tag),)), principal="ace")


def test_slot_busy_is_a_failed_closed_receipt(v2rig: V2Rig) -> None:
    a = v2rig.v2.execute(_create("8"), principal="ace").ops[0]
    b = v2rig.v2.execute(_create("23"), principal="ace").ops[0]
    v2rig.v2.execute(Plan(B, "s", (Op(OpKind.modify, a.addr, {"action": "start"}, expect_tag=a.tag),)), principal="ace")
    with pytest.raises(WriteFailed):
        v2rig.v2.execute(Plan(B, "s", (Op(OpKind.modify, b.addr, {"action": "start"}, expect_tag=b.tag),)),
                         principal="ace")
    assert v2rig.rig.fb.v2_configs[b.addr.id]["status"] == "inactive"
    assert _host_kinds(v2rig)[-1] == HostKind.config_receipt.value  # the failed plan still closed


def test_crash_after_intent_reconciled_by_tag(v2rig: V2Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    r = v2rig
    calls: list[str] = []
    real = r.v2.w._session.send_v2

    def die(method: str, path: str, body: Any = None) -> Any:
        calls.append(method)
        real(method, path, body)  # the POST lands; the process dies before the readback
        raise SystemExit("kill -9 stand-in")

    monkeypatch.setattr(r.v2.w._session, "send_v2", die)
    with pytest.raises(SystemExit):
        r.v2.execute(_create("8"), principal="ace")
    monkeypatch.undo()
    r.v2.close()
    v = V2Writer.open(r.rig.w, r.rig.tmp / "journal", r.rig.tmp / "state.db")
    try:
        (rec,) = v.recovered
        (op,) = rec.ops
        assert op.outcome is OpOutcome.ok and op.addr.id in r.rig.fb.v2_configs
        assert v.store.lookup(B, CFG, op.addr.id) is not None  # ours again after recovery
    finally:
        v.close()
    assert calls == ["POST"]


def test_accepted_start_that_does_not_activate_is_unverified(v2rig: V2Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The bridge answers 200 to `{action: start}` but the configuration stays inactive (another app took the
    slot between): the op is `lost_race`, the plan closes and raises; it is never recorded as `ok`."""
    from hue_bridge_ui.writer.errors import WriteUnverified
    op = v2rig.v2.execute(_create("8"), principal="ace").ops[0]
    fb = v2rig.rig.fb
    real = fb.v2

    def accept_only(method: str, path: str, key: str | None, body: Any) -> Any:
        if method == "PUT" and isinstance(body, dict) and body.get("action") == "start":
            return 200, {"errors": [], "data": [{"rid": op.addr.id, "rtype": "entertainment_configuration"}]}
        return real(method, path, key, body)
    monkeypatch.setattr(fb, "v2", accept_only)
    with pytest.raises(WriteUnverified) as e:
        v2rig.v2.execute(Plan(B, "s", (Op(OpKind.modify, op.addr, {"action": "start"}, expect_tag=op.tag),)),
                         principal="ace")
    assert e.value.receipt.ops[0].outcome is OpOutcome.lost_race  # type: ignore[attr-defined]


def test_create_by_locations_only_members_are_judged(v2rig: V2Rig) -> None:
    """The real bridge streams to `locations.service_locations` (entertainment services): members come from there
    too, so a non-streamable or missing service is refused exactly like a light_services member."""
    from tests.fakebridge import FakeBridge

    def body(*lights: str) -> dict[str, Any]:
        return {"type": "entertainment_configuration", "metadata": {"name": "fx"}, "configuration_type": "other",
                "locations": {"service_locations": [
                    {"service": {"rid": "e" + FakeBridge.light_rid(x)[1:], "rtype": "entertainment"},
                     "positions": [{"x": 0, "y": 0, "z": 0}]} for x in lights]}}
    op = v2rig.v2.execute(Plan(B, "fx", (Op(OpKind.create, Address(CFG, "$ref:c"), body("8", "24")),)),
                          principal="ace").ops[0]
    assert op.outcome is OpOutcome.ok
    assert sorted(x["rid"] for x in v2rig.rig.fb.v2_configs[op.addr.id]["light_services"]) == \
        sorted(FakeBridge.light_rid(x) for x in ("8", "24"))
    with pytest.raises(WriteRefused, match="light_not_streamable"):
        v2rig.v2.execute(Plan(B, "fx", (Op(OpKind.create, Address(CFG, "$ref:c"), body("1")),)), principal="ace")
    bad = body("8")
    bad["locations"]["service_locations"][0]["service"]["rid"] = "0d521b23-f55a-47cd-bf66-0de09f8318fb"
    with pytest.raises(WriteRefused, match="entertainment_service_missing"):
        v2rig.v2.execute(Plan(B, "fx", (Op(OpKind.create, Address(CFG, "$ref:c"), bad),)), principal="ace")


# ---------------------------------------------------------------- start and stop shape refusals
def _rename(op: Any, name: str) -> Plan:
    return Plan(B, "fx:mv", (Op(OpKind.modify, op.addr, {"metadata": {"name": name}}, expect_tag=op.tag),))


def test_rename_keeps_the_ownership_tag(v2rig: V2Rig) -> None:
    op = v2rig.v2.execute(_create("8"), principal="ace").ops[0]
    rc = v2rig.v2.execute(_rename(op, "Renamed"), principal="ace")
    name = v2rig.rig.fb.v2_configs[op.addr.id]["metadata"]["name"]
    assert rc.ops[0].outcome is OpOutcome.ok and name.startswith("Renamed") and name.endswith(op.tag)
    v2rig.v2.execute(Plan(B, "s", (Op(OpKind.modify, op.addr, {"action": "start"}, expect_tag=op.tag),)),
                     principal="ace")  # still ours: not refused identity_mismatch


def test_membership_edit_verified_by_readback(v2rig: V2Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    from hue_bridge_ui.writer.errors import WriteUnverified
    from tests.fakebridge import FakeBridge
    op = v2rig.v2.execute(_create("8"), principal="ace").ops[0]
    fb, real = v2rig.rig.fb, v2rig.rig.fb.v2

    def ack_only(method: str, path: str, key: str | None, body: Any) -> Any:
        if method == "PUT" and isinstance(body, dict) and "light_services" in body:
            return 200, {"errors": [], "data": [{"rid": op.addr.id, "rtype": "entertainment_configuration"}]}
        return real(method, path, key, body)
    monkeypatch.setattr(fb, "v2", ack_only)
    with pytest.raises(WriteUnverified):
        v2rig.v2.execute(Plan(B, "e", (Op(OpKind.modify, op.addr, {"light_services": [
            {"rid": FakeBridge.light_rid("23"), "rtype": "light"}]}, expect_tag=op.tag),)), principal="ace")


@pytest.mark.parametrize("where", ["transport", "readback"])
def test_ambiguous_create_failure_keeps_the_plan_for_settlement(v2rig: V2Rig, monkeypatch: pytest.MonkeyPatch,
                                                                 where: str) -> None:
    """The POST lands, then the response (or the readback) is lost: the create is never closed out of the receipt;
    the plan is settled from the live bridge by tag, so the landed configuration stays ours."""
    from hue_bridge_ui.bridge.client import BridgeError
    r = v2rig
    send = r.v2.w._session.send_v2

    def lost(method: str, path: str, body: Any = None) -> Any:
        out = send(method, path, body)
        if where == "transport":
            raise BridgeError("ReadTimeout on POST")
        return out
    monkeypatch.setattr(r.v2.w._session, "send_v2", lost)
    if where == "readback":
        monkeypatch.setattr(r.v2, "_read", lambda cid: (_ for _ in ()).throw(BridgeError("readback reset")))
    with pytest.raises(WriteFailed):
        r.v2.execute(_create("8"), principal="ace")
    monkeypatch.undo()
    (cid,) = list(r.rig.fb.v2_configs)
    assert r.v2.store.lookup(B, CFG, cid) is not None  # settled in-line from the live bridge, by tag
    assert pending_config_plans(r.v2.journal) == {}


def test_recovery_only_settles_this_bridges_plans(v2rig: V2Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    r = v2rig
    real = r.v2.w._session.send_v2

    def die(method: str, path: str, body: Any = None) -> Any:
        real(method, path, body)
        raise SystemExit("kill -9 stand-in")
    monkeypatch.setattr(r.v2.w._session, "send_v2", die)
    with pytest.raises(SystemExit):
        r.v2.execute(_create("8"), principal="ace")
    monkeypatch.undo()
    r.v2.close()
    monkeypatch.setattr(r.rig.w, "bridge_id", "OTHERBRIDGE00000")
    v = V2Writer.open(r.rig.w, r.rig.tmp / "journal", r.rig.tmp / "state.db")
    try:
        assert v.recovered == []  # another bridge's open plan is not closed from this bridge's live state
    finally:
        v.close()


# ---------------------------------------------------------------- streamer and membership checks
def _ack_then(fb: Any, monkeypatch: pytest.MonkeyPatch, status: int, envelope: dict[str, Any]) -> None:
    """The fake bridge applies the POST for real, then answers with `status` + `envelope` (the answer is lost)."""
    real = fb.v2

    def lossy(method: str, path: str, key: str | None, body: Any) -> Any:
        code, out = real(method, path, key, body)
        if method == "POST":
            data = out.get("data") if envelope.get("data") == "same" else envelope.get("data", [])
            return status, {**envelope, "data": data}
        return code, out
    monkeypatch.setattr(fb, "v2", lossy)


@pytest.mark.parametrize("status,envelope", [
    (500, {"errors": [{"description": "internal error"}]}),
    (502, {"errors": [{"description": "bad gateway"}]}),
    (207, {"errors": [{"description": "partly applied"}], "data": "same"}),
    (200, {"errors": []}),  # 2xx with no resource id
])
def test_non_definite_answers_settle_the_create(v2rig: V2Rig, monkeypatch: pytest.MonkeyPatch, status: int,
                                                 envelope: dict[str, Any]) -> None:
    _ack_then(v2rig.rig.fb, monkeypatch, status, envelope)
    with pytest.raises(WriteFailed):
        v2rig.v2.execute(_create("8"), principal="ace")
    (cid,) = list(v2rig.rig.fb.v2_configs)
    assert v2rig.v2.store.lookup(B, CFG, cid) is not None and pending_config_plans(v2rig.v2.journal) == {}


def test_start_judges_the_live_members(v2rig: V2Rig) -> None:
    from tests.fakebridge import FakeBridge
    op = v2rig.v2.execute(_create("8"), principal="ace").ops[0]
    v2rig.rig.fb.v2_configs[op.addr.id]["light_services"] = [{"rid": FakeBridge.light_rid("1"), "rtype": "light"}]
    with pytest.raises(WriteRefused, match="light_not_streamable"):
        v2rig.v2.execute(Plan(B, "s", (Op(OpKind.modify, op.addr, {"action": "start"}, expect_tag=op.tag),)),
                         principal="ace")
    assert v2rig.rig.fb.v2_configs[op.addr.id]["status"] == "inactive"


def test_start_verified_against_our_application(v2rig: V2Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    from hue_bridge_ui.writer.errors import WriteUnverified
    op = v2rig.v2.execute(_create("8"), principal="ace").ops[0]
    fb, real = v2rig.rig.fb, v2rig.rig.fb.v2

    def other_streamer(method: str, path: str, key: str | None, body: Any) -> Any:
        out = real(method, path, key, body)
        if method == "PUT" and isinstance(body, dict) and body.get("action") == "start":
            fb.v2_configs[op.addr.id]["active_streamer"] = {"rid": "c8a66e4b-0ccb-454f-8876-9e1011b3534c",
                                                            "rtype": "auth_v1"}
        return out
    monkeypatch.setattr(fb, "v2", other_streamer)
    with pytest.raises(WriteUnverified):
        v2rig.v2.execute(Plan(B, "s", (Op(OpKind.modify, op.addr, {"action": "start"}, expect_tag=op.tag),)),
                         principal="ace")


def test_create_verifies_requested_positions(v2rig: V2Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    from hue_bridge_ui.writer.errors import WriteUnverified
    from tests.fakebridge import FakeBridge
    fb, real = v2rig.rig.fb, v2rig.rig.fb.v2
    ent = "e" + FakeBridge.light_rid("8")[1:]
    body = {"type": "entertainment_configuration", "metadata": {"name": "fx"}, "configuration_type": "other",
            "locations": {"service_locations": [{"service": {"rid": ent, "rtype": "entertainment"},
                                                 "positions": [{"x": 1.0, "y": 0.0, "z": 0.0}]}]}}

    def moved(method: str, path: str, key: str | None, body: Any) -> Any:
        code, out = real(method, path, key, body)
        if method == "POST":
            for c in fb.v2_configs.values():
                c["locations"]["service_locations"][0]["positions"] = [{"x": 0.0, "y": 0.0, "z": 0.0}]
        return code, out
    monkeypatch.setattr(fb, "v2", moved)
    with pytest.raises(WriteUnverified):
        v2rig.v2.execute(Plan(B, "fx", (Op(OpKind.create, Address(CFG, "$ref:c"), body),)), principal="ace")


def test_positions_compare_tolerates_bridge_fields() -> None:
    from hue_bridge_ui.writer.v2 import locations_match
    want = {"service_locations": [{"service": {"rid": "e1", "rtype": "entertainment"},
                                   "positions": [{"x": 0.5, "y": 0.0, "z": 0.0}]}]}
    got = {"service_locations": [{"service": {"rid": "e1", "rtype": "entertainment"}, "equalization_factor": 1.0,
                                  "position": {"x": 0.5, "y": 0.0, "z": 0.0},
                                  "positions": [{"x": 0.50000001, "y": 0.0, "z": 0.0}]}]}
    assert locations_match(want, got) and not locations_match(want, {"service_locations": []})


# ---------------------------------------------------------------- readback and settle
def _start(op: Any) -> Plan:
    return Plan(B, "s", (Op(OpKind.modify, op.addr, {"action": "start"}, expect_tag=op.tag),))


def test_start_rejudges_members_changed_after_validation(v2rig: V2Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The members change between `_validate` and the write-time read; the tag is kept."""
    from tests.fakebridge import FakeBridge
    op = v2rig.v2.execute(_create("8"), principal="ace").ops[0]
    fb = v2rig.rig.fb
    real = v2rig.v2._read

    def swap(cid: str) -> Any:
        fb.v2_configs[cid]["light_services"] = [{"rid": FakeBridge.light_rid("1"), "rtype": "light"}]
        return real(cid)
    monkeypatch.setattr(v2rig.v2, "_read", swap)
    with pytest.raises(WriteFailed, match="light_not_streamable"):
        v2rig.v2.execute(_start(op), principal="ace")
    assert fb.v2_configs[op.addr.id]["status"] == "inactive"
    assert not [w for w in fb.v2_writes if w[0] == "PUT"]


def test_application_id_failure_after_start_is_settled_not_lost(v2rig: V2Rig,
                                                                monkeypatch: pytest.MonkeyPatch) -> None:
    """PUT + readback succeed, GET /auth/v1 fails: the op is in the receipt (settled), not dropped."""
    from hue_bridge_ui.bridge.client import BridgeError
    op = v2rig.v2.execute(_create("8"), principal="ace").ops[0]

    def boom() -> str:
        raise BridgeError("auth/v1 reset")
    monkeypatch.setattr(v2rig.rig.w.reader, "application_id", boom)
    with pytest.raises(WriteFailed):
        v2rig.v2.execute(_start(op), principal="ace")
    last = [r for r in v2rig.v2.journal.records() if r.kind is HostKind.config_receipt][-1]
    ops = last.payload["receipt"]["ops"]
    assert len(ops) == 1 and ops[0]["outcome"] == "unknown"


@pytest.mark.parametrize("field,value", [("name", "Other name"), ("configuration_type", "screen")])
def test_create_verifies_name_and_type(v2rig: V2Rig, monkeypatch: pytest.MonkeyPatch, field: str,
                                       value: str) -> None:
    """Readback keeps tag, members, positions but differs in the name or the type."""
    from hue_bridge_ui.writer.errors import WriteUnverified
    fb, real = v2rig.rig.fb, v2rig.rig.fb.v2

    def drift(method: str, path: str, key: str | None, body: Any) -> Any:
        code, out = real(method, path, key, body)
        if method == "POST":
            for c in fb.v2_configs.values():
                if field == "name":
                    tag = c["metadata"]["name"].rsplit(" ", 1)[1]
                    c["metadata"]["name"] = f"{value} {tag}"
                else:
                    c[field] = value
        return code, out
    monkeypatch.setattr(fb, "v2", drift)
    with pytest.raises(WriteUnverified):
        v2rig.v2.execute(_create("8"), principal="ace")


def test_unknown_create_is_claimed_when_it_lands_later(v2rig: V2Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The POST's answer is lost and the settlement read does not show it yet (it lands after);
    the next open claims it by tag, so it is ours by receipt (`host_created`), not a recovered_claim."""
    from hue_bridge_ui.bridge.client import BridgeError
    r = v2rig
    fb, real = r.rig.fb, r.rig.fb.v2
    held: list[Any] = []

    def late(method: str, path: str, key: str | None, body: Any) -> Any:
        if method == "POST":
            held.append((method, path, key, body))
            raise BridgeError("ReadTimeout on POST")
        return real(method, path, key, body)
    monkeypatch.setattr(fb, "v2", late)
    with pytest.raises(WriteFailed):
        r.v2.execute(_create("8"), principal="ace")
    monkeypatch.undo()
    assert pending_config_plans(r.v2.journal) == {} and not fb.v2_configs  # closed as unknown
    real(*held[0])  # the POST finishes after the settlement read
    (cid,) = list(fb.v2_configs)
    assert r.v2.store.lookup(B, CFG, cid) is None
    r.v2.close()
    v = V2Writer.open(r.rig.w, r.rig.tmp / "journal", r.rig.tmp / "state.db")
    try:
        assert v.store.lookup(B, CFG, cid) is not None
        (rec,) = [x for x in v.recovered if x.ops and x.ops[0].addr.id == cid]
        assert rec.ops[0].outcome is OpOutcome.ok
    finally:
        v.close()


def test_positions_compare_with_an_absolute_tolerance() -> None:
    """0.50049 vs 0.50051 differ by 2e-5 but round to different thousandths."""
    from hue_bridge_ui.writer.v2 import locations_match

    def loc(x: float) -> dict[str, Any]:
        return {"service_locations": [{"service": {"rid": "e1", "rtype": "entertainment"},
                                       "positions": [{"x": x, "y": 0.0, "z": 0.0}]}]}
    assert locations_match(loc(0.50049), loc(0.50051))
    assert not locations_match(loc(0.5), loc(0.502))


# ---------------------------------------------------------------- consolidation pass
def _copy_tag_onto_foreign(fb: Any, cid: str, foreign_key: str) -> str:
    """Delete `cid` on the bridge and create a foreign configuration carrying its tagged name."""
    name = fb.v2_configs[cid]["metadata"]["name"]
    del fb.v2_configs[cid]
    fb.extra_keys[foreign_key] = "foreign"
    code, out = fb.v2("POST", "/clip/v2/resource/entertainment_configuration", foreign_key,
                      {"type": "entertainment_configuration", "metadata": {"name": name}, "configuration_type": "other",
                       "light_services": [{"rid": fb.light_rid("8"), "rtype": "light"}]})
    assert code == 200
    return str(out["data"][0]["rid"])


def test_acknowledged_create_is_never_resolved_by_tag(v2rig: V2Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The POST acknowledges id A, the readback fails, A is deleted and a foreign
    configuration copies the tag before settlement: the receipt holds `unknown` AT A (never B), in-line and on
    the next open."""
    from hue_bridge_ui.bridge.client import BridgeError
    from tests.fakebridge import synthetic_key
    r, fb = v2rig, v2rig.rig.fb
    acked: list[str] = []
    real_read = r.v2._read

    def readback_fails(cid: str) -> Any:
        acked.append(cid)
        raise BridgeError("readback reset")
    monkeypatch.setattr(r.v2, "_read", readback_fails)
    real_live = r.v2.configs

    def live_after_swap() -> Any:  # the settlement read: A is gone, B carries A's tag
        if len(fb.v2_configs) == 1 and acked[0] in fb.v2_configs:
            foreign.append(_copy_tag_onto_foreign(fb, acked[0], synthetic_key()))
        return real_live()
    foreign: list[str] = []
    monkeypatch.setattr(r.v2, "configs", live_after_swap)
    with pytest.raises(WriteFailed):
        r.v2.execute(_create("8"), principal="ace")
    monkeypatch.undo()
    (a,), (b,) = acked, foreign
    last = [x for x in r.v2.journal.records() if x.kind is HostKind.config_receipt][-1].payload["receipt"]["ops"]
    assert [(o["addr"], o["outcome"]) for o in last] == [[f"/clip/v2/resource/entertainment_configuration/{a}",
                                                         "unknown"]] or \
        [(o["addr"].rsplit("/", 1)[1], o["outcome"]) for o in last] == [(a, "unknown")]
    assert r.v2.store.lookup(B, CFG, b) is None
    r.v2.close()
    v = V2Writer.open(r.rig.w, r.rig.tmp / "journal", r.rig.tmp / "state.db")
    try:
        assert v.store.lookup(B, CFG, b) is None and v.recovered == []
    finally:
        v.close()


def test_resolving_one_unknown_create_does_not_resurrect_a_deleted_sibling(v2rig: V2Rig,
                                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """Plan creates A (ok) and B (unknown); A is deleted; B appears; resolving B
    re-journals the receipt and the index does not bring A back."""
    from hue_bridge_ui.bridge.client import BridgeError
    from tests.fakebridge import FakeBridge
    r, fb, real = v2rig, v2rig.rig.fb, v2rig.rig.fb.v2
    held: list[Any] = []

    def late(method: str, path: str, key: str | None, body: Any) -> Any:
        if method == "POST" and (body.get("metadata") or {}).get("name", "").startswith("b "):
            held.append((method, path, key, body))
            raise BridgeError("ReadTimeout on POST")
        return real(method, path, key, body)
    monkeypatch.setattr(fb, "v2", late)
    mk = lambda ref, name: Op(OpKind.create, Address(CFG, ref), {  # noqa: E731
        "type": "entertainment_configuration", "metadata": {"name": name}, "configuration_type": "other",
        "light_services": [{"rid": FakeBridge.light_rid("8"), "rtype": "light"}]})
    with pytest.raises(WriteFailed):
        r.v2.execute(Plan(B, "fx:two", (mk("$ref:a", "a cfg"), mk("$ref:b", "b cfg"))), principal="ace")
    monkeypatch.undo()
    (a,) = list(fb.v2_configs)
    rc = r.v2.store.lookup(B, CFG, a)
    assert rc is not None and [o.outcome for o in rc.ops] == [OpOutcome.ok, OpOutcome.unknown]
    tag_a = rc.ops[0].tag
    r.v2.execute(Plan(B, "fx:gc", (Op(OpKind.delete, Address(CFG, a), expect_tag=tag_a),)), principal="ace",
                 confirm=f"delete /clip/v2/resource/entertainment_configuration/{a}")
    assert r.v2.store.lookup(B, CFG, a) is None
    real(*held[0])  # B lands after the settlement read
    (b,) = list(fb.v2_configs)
    assert r.v2.resolve_unknown() and r.v2.store.lookup(B, CFG, b) is not None
    assert r.v2.store.lookup(B, CFG, a) is None  # the completed delete stands
    r.v2.store.close()  # rebuild from the journal says the same
    from hue_bridge_ui.stream.journal import HostOpsStore
    s = HostOpsStore(r.rig.tmp / "rebuilt.db")
    try:
        s.roll_forward(r.v2.journal)
        assert s.lookup(B, CFG, a) is None and s.lookup(B, CFG, b) is not None
    finally:
        s.close()


def test_delete_refuses_while_a_foreign_rule_names_the_v1_mirror(v2rig: V2Rig) -> None:
    """Deleting a configuration deletes its v1 Entertainment group; a foreign rule acting on that
    group blocks the delete at validation AND at write time."""
    from hue_bridge_ui.writer.errors import WriteFailed as WF
    r, fb = v2rig, v2rig.rig.fb
    op = r.v2.execute(_create("8"), principal="ace").ops[0]
    gid = fb.v2_configs[op.addr.id]["id_v1"].rsplit("/", 1)[1]
    rule = {"name": "foreign rule", "owner": r.rig.foreign, "status": "enabled",
            "conditions": [{"address": "/sensors/1/state/daylight", "operator": "eq", "value": "true"}],
            "actions": [{"address": f"/groups/{gid}/action", "method": "PUT", "body": {"on": True}}]}
    fb.dump["rules"]["9901"] = rule
    plan = Plan(B, "fx:gc", (Op(OpKind.delete, op.addr, expect_tag=op.tag),))
    confirm = f"delete /clip/v2/resource/entertainment_configuration/{op.addr.id}"
    with pytest.raises(WriteRefused) as e:
        r.v2.execute(plan, principal="ace", confirm=confirm)
    assert e.value.code.value == "OWNERSHIP" and "9901" in str(e.value)
    del fb.dump["rules"]["9901"]
    real = r.v2._read

    def rule_appears(cid: str) -> Any:  # added between _validate and the DELETE
        fb.dump["rules"]["9901"] = rule
        return real(cid)
    import unittest.mock as um
    with um.patch.object(r.v2, "_read", rule_appears), pytest.raises(WF, match="9901"):
        r.v2.execute(plan, principal="ace", confirm=confirm)
    assert op.addr.id in fb.v2_configs and gid in fb.dump["groups"]
    assert not [w for w in fb.v2_writes if w[0] == "DELETE"]


def test_acknowledged_id_is_journaled_before_the_readback(v2rig: V2Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The POST acknowledges A, the process dies in the readback, A is deleted and a foreign
    configuration copies the tag; the next open settles the plan `unknown` AT A from the journal alone."""
    from tests.fakebridge import synthetic_key
    r, fb = v2rig, v2rig.rig.fb

    def die(cid: str) -> Any:
        raise SystemExit("kill -9 stand-in in the readback")
    monkeypatch.setattr(r.v2, "_read", die)
    with pytest.raises(SystemExit):
        r.v2.execute(_create("8"), principal="ace")
    monkeypatch.undo()
    (a,) = list(fb.v2_configs)
    b = _copy_tag_onto_foreign(fb, a, synthetic_key())
    r.v2.close()
    v = V2Writer.open(r.rig.w, r.rig.tmp / "journal", r.rig.tmp / "state.db")
    try:
        (rec,) = v.recovered
        assert [(o.addr.id, o.outcome) for o in rec.ops] == [(a, OpOutcome.unknown)]
        assert v.store.lookup(B, CFG, b) is None
    finally:
        v.close()


# ---------------------------------------------------------------- v2 invariants (red first)
@pytest.mark.parametrize("held_by", ["ours_config_other_app", "other_config"])
def test_start_refused_while_another_app_holds_the_slot(v2rig: V2Rig, held_by: str) -> None:
    """A v2 {action: start} is refused, with nothing sent, while any configuration is active under another app's
    streamer: our own configuration taken over, or another configuration streaming."""
    r, fb = v2rig, v2rig.rig.fb
    op = r.v2.execute(_create("8"), principal="ace").ops[0]
    if held_by == "ours_config_other_app":
        fb.v2_configs[op.addr.id].update(status="active", active_streamer={"rid": "sync-box", "rtype": "auth_v1"})
    else:
        fb.v2_configs["tv"] = {"id": "tv", "status": "active", "metadata": {"name": "TV"}, "channels": [],
                               "light_services": [], "active_streamer": {"rid": "sync-box", "rtype": "auth_v1"}}
    n = len(fb.v2_writes)
    with pytest.raises(WriteFailed, match="SLOT_BUSY: slot_held_by_another_app"):  # write-time refusal: plan closed
        r.v2.execute(Plan(B, "s", (Op(OpKind.modify, op.addr, {"action": "start"}, expect_tag=op.tag),)),
                     principal="ace")
    assert len(fb.v2_writes) == n  # nothing sent


# ---------------------------------------------------------------- start/stop latency
def _count_reads(monkeypatch: pytest.MonkeyPatch, reader: Any) -> dict[str, int]:
    n = {"full": 0, "entertainment_configuration": 0}
    real_full, real_v2 = reader.full, reader.get_v2

    def full() -> Any:
        n["full"] += 1
        return real_full()

    def get_v2(rtype: str, *a: Any) -> Any:
        n[rtype] = n.get(rtype, 0) + 1
        return real_v2(rtype, *a)
    monkeypatch.setattr(reader, "full", full)
    monkeypatch.setattr(reader, "get_v2", get_v2)
    return n


def test_actions_are_judged_without_a_full_bridge_read(v2rig: V2Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """A configuration's members are lights and its ownership is receipt + tag, so start/stop are judged on the
    lights alone (a full GET is ~0.46 s on a bridge; start read it three times: 3.2-4.8 s live)."""
    r = v2rig
    op = r.v2.execute(_create("8", "23"), principal="ace").ops[0]
    n = _count_reads(monkeypatch, r.rig.w.reader)
    r.v2.execute(Plan(B, "s", (Op(OpKind.modify, op.addr, {"action": "start"}, expect_tag=op.tag),)), principal="ace")
    assert n["full"] == 0
    r.v2.execute(Plan(B, "s", (Op(OpKind.modify, op.addr, {"action": "stop"}, expect_tag=op.tag),)), principal="ace")
    assert n["full"] == 0


def test_delete_still_reads_the_full_bridge_for_mirror_referrers(v2rig: V2Rig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Deleting a configuration deletes its v1 group: any v1 class may name it, so a delete keeps the full view."""
    r = v2rig
    op = r.v2.execute(_create("8"), principal="ace").ops[0]
    n = _count_reads(monkeypatch, r.rig.w.reader)
    r.v2.execute(Plan(B, "d", (Op(OpKind.delete, op.addr, expect_tag=op.tag),)), principal="ace",
                 confirm=f"delete /clip/v2/resource/entertainment_configuration/{op.addr.id}")
    assert n["full"] >= 2  # validation + write time
