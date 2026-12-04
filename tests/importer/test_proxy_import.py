"""The independent recorder binds import status changes to current verified WAL intents."""
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.core.address import Class, Resource, parse
from hue_bridge_ui.core.adopt import adopt_fingerprint
from hue_bridge_ui.core.receipts import RecordKind
from hue_bridge_ui.writer.journal import Journal
from hue_bridge_ui.importer import flow
from tests._fixtures import DEV_BRIDGE
from tests.harness.recording_proxy import RecordingProxy
from tests.importer.conftest import IRig, MID_CLOSET


def test_proxy_requires_current_import_intent(irig: IRig, monkeypatch: Any, pki_dir: Any) -> None:
    proxy = RecordingProxy(DEV_BRIDGE, "127.0.0.1", 443, pki_dir.ca, irig.w.reader, {}, irig.tmp / "proxy.jsonl")
    proxy.journal = irig.tmp / "j" / "j.jsonl"
    send = irig.w._session.send
    permits: list[tuple[bool, str]] = []
    def record(method: str, path: str, body: Any = None) -> Any:
        if method == "PUT" and body and set(body) == {"status"}:
            permits.append(proxy.permit(method, parse(path), body, "web"))
            assert permits[-1] == (True, "import_status_journaled")
        return send(method, path, body)
    monkeypatch.setattr(irig.w._session, "send", record)
    try:
        iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
        rid = p.enabled[0]
        assert not proxy.permit("PUT", parse(f"/rules/{rid}"), {"status": "disabled"}, "web")[0]
        flow.start_trial(irig.be, DEV_BRIDGE, iid)
        assert not proxy.permit("PUT", parse(f"/rules/{rid}"), {"status": "disabled"}, "web")[0]
        # an ace status modify of the adopted original (and its revert) is a journaled permit too
        from hue_bridge_ui.core.address import Address
        from hue_bridge_ui.core.receipts import OpKind
        from hue_bridge_ui.writer.writer import Op, Plan
        m = irig.w.execute(Plan(DEV_BRIDGE, "probe", (Op(OpKind.modify, Address(Class.rules, rid), {"status": "enabled"},
                                                         expect_tag=None),)), principal="ace")
        irig.w.revert(m.receipt_id, principal="ace")
        assert not proxy.permit("PUT", parse(f"/rules/{rid}"), {"status": "enabled"}, "web")[0]
        flow.restore(irig.be, DEV_BRIDGE, iid)
        assert len(permits) == 10
        assert not proxy.permit("PUT", parse(f"/rules/{rid}"), {"status": "enabled"}, "web")[0]
    finally:
        proxy._up.close()


def test_status_modify_permit_needs_a_live_binding(irig: IRig, pki_dir: Any) -> None:
    """A journaled ace status modify is permitted only while the WAL holds a binding whose owner/pre-image hold."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    addr = parse(f"/rules/{rid}")
    path = irig.tmp / "modify-journal.jsonl"
    j = Journal(path)
    try:
        j.append(RecordKind.intent, {"receipt_id": "rc_m", "op": 0, "kind": "modify", "method": "PUT",
                 "path": f"/rules/{rid}", "body": {"status": "enabled"}, "pre_image": {}, "tag": None,
                 "plan": {"automation_id": "probe", "principal": "ace", "source_snapshot": {}}})
    finally:
        j.close()
    proxy = RecordingProxy(DEV_BRIDGE, "127.0.0.1", 443, pki_dir.ca, irig.w.reader, {}, irig.tmp / "m.jsonl")
    proxy.journal = path
    try:
        assert not proxy.permit("PUT", addr, {"status": "enabled"}, "web")[0], "no binding: refused"
    finally:
        proxy._up.close()


@pytest.mark.parametrize("bad", [None, "principal", "bridge", "fingerprint", "outcome", "status", "nonce", "chain"])
def test_import_permit_predicates(irig: IRig, bad: str | None, pki_dir: Any) -> None:
    """A real fsynced WAL with one current intent; change each authority leg independently."""
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    addr = parse(f"/rules/{rid}")
    live = Resource(Class.rules, rid, dict(irig.w.reader.get_class(f"rules/{rid}")))
    path = irig.tmp / "permit-journal.jsonl"
    bridge = "0000000000000001" if bad == "bridge" else DEV_BRIDGE
    j = Journal(path)
    try:
        j.append(RecordKind.import_record, {"import_id": iid, "bridge_id": bridge, "state": "diffed",
                 "record": {"fingerprints": {f"/rules/{rid}": "wrong" if bad == "fingerprint" else adopt_fingerprint(live)}}})
        j.append(RecordKind.intent, {"receipt_id": "rc_probe", "op": 0, "kind": "adopt", "method": "PUT",
                 "path": f"/rules/{rid}", "body": {"status": "disabled"}, "pre_image": dict(live.body),
                 "adopt": {"foreign_owner": live.body.get("owner"), "import_id": iid,
                           "written_status": "enabled" if bad == "status" else "disabled"},
                 "plan": {"automation_id": "probe", "principal": "apollo" if bad == "principal" else "ace",
                          "source_snapshot": {"import_id": iid}}})
        if bad == "outcome":
            j.append(RecordKind.outcome, {"receipt_id": "rc_probe", "op": 0, "outcome": "ok", "post_image": {}})
    finally:
        j.close()
    if bad == "chain":
        text = path.read_text()
        path.write_text(text.replace('"disabled"', '"enabled"', 1))  # deliberate hash mismatch, not re-signed
    proxy = RecordingProxy(DEV_BRIDGE, "127.0.0.1", 443, pki_dir.ca, irig.w.reader, {}, irig.tmp / "predicates.jsonl")
    proxy.journal = path
    proxy.import_canary_check = lambda a: bad != "nonce"
    try:
        if bad == "chain":
            from hue_bridge_ui.core.receipts import ChainError
            with pytest.raises(ChainError):
                proxy.permit("PUT", addr, {"status": "disabled"}, "web")
        else:
            assert proxy.permit("PUT", addr, {"status": "disabled"}, "web")[0] is (bad is None)
        assert not proxy.permit("PUT", addr, {"status": "disabled"}, "canary")[0]
    finally:
        proxy._up.close()


@pytest.mark.parametrize("drift", ["deleted_original", "rejournaled_adopt"])
def test_status_modify_permit_follows_the_store_projection(irig: IRig, pki_dir: Any, drift: str) -> None:
    """The proxy's binding map ends a binding where the store does (a delete of the adopted
    original) and never revives one from a re-journaled adopt receipt; a status modify on it is then refused."""
    from hue_bridge_ui.core.receipts import OpKind, OpOutcome, ReceiptOp
    from hue_bridge_ui.writer.journal import receipt_from_json, receipt_to_json
    iid, p = flow.propose_import(irig.be, DEV_BRIDGE, MID_CLOSET)
    rid = p.enabled[0]
    addr = parse(f"/rules/{rid}")
    live = dict(irig.w.reader.get_class(f"rules/{rid}"))
    adopt = ReceiptOp(addr, OpKind.adopt, live, live, OpOutcome.ok, frozenset(), None,
                      __import__("hue_bridge_ui.core.receipts", fromlist=["AdoptLeg"]).AdoptLeg(live.get("owner"), iid,
                                                                                         live.get("status")))
    from hue_bridge_ui.core.receipts import Receipt
    ra = Receipt("rc_a", DEV_BRIDGE, "probe", "t", "ace", (adopt,), {})
    path = irig.tmp / "drift-journal.jsonl"
    j = Journal(path)
    try:
        j.append(RecordKind.write_log, {"receipt": receipt_to_json(ra), "source_snapshot": {}})
        if drift == "deleted_original":
            d = ReceiptOp(addr, OpKind.delete, live, None, OpOutcome.ok)
            j.append(RecordKind.write_log, {"receipt": receipt_to_json(
                Receipt("rc_d", DEV_BRIDGE, "probe", "t", "ace", (d,), {"foreign_delete": True})), "source_snapshot": {}})
        else:
            rel = ReceiptOp(addr, OpKind.release, live, live, OpOutcome.ok, frozenset(), None, adopt.adopt)
            j.append(RecordKind.write_log, {"receipt": receipt_to_json(
                Receipt("rc_r", DEV_BRIDGE, "probe", "t", "ace", (rel,), {})), "source_snapshot": {}})
            j.append(RecordKind.write_log, {"receipt": receipt_to_json(ra), "source_snapshot": {}})  # resolve_unknown
        j.append(RecordKind.intent, {"receipt_id": "rc_m", "op": 0, "kind": "modify", "method": "PUT",
                 "path": f"/rules/{rid}", "body": {"status": "disabled"}, "pre_image": live, "tag": None,
                 "plan": {"automation_id": "probe", "principal": "ace", "source_snapshot": {}}})
    finally:
        j.close()
    assert receipt_from_json(receipt_to_json(ra)) == ra
    proxy = RecordingProxy(DEV_BRIDGE, "127.0.0.1", 443, pki_dir.ca, irig.w.reader, {}, irig.tmp / "d.jsonl")
    proxy.journal = path
    try:
        assert not proxy.permit("PUT", addr, {"status": "disabled"}, "web")[0]
    finally:
        proxy._up.close()
