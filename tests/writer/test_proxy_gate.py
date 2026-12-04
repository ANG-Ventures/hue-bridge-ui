"""The ownership gate can go red: the recording proxy's permit check is independent of BridgeWriter.

Each mutation here disables ONE writer-side guard and drives a write the guard would have
refused; the proxy must record it `permitted=False` (an unexplained line). Offline tier only.
"""

from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.writer.allowlist import Allowlist
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import WriteFailed, WriteUnverified
from hue_bridge_ui.writer.writer import BridgeWriter, Op, Plan
from tests.conftest import raw_dump
from tests.fakebridge import PKI, FakeBridge, make_pki, serve, synthetic_key
from tests.harness.recording_proxy import RecordingProxy, make_reader, serve_proxy
from tests.writer.conftest import foreign_owner_raw

B = DEV_BRIDGE
# verb held in a name: the tests drive the proxy, they are not a mutator (tests/test_exemptions.py)
PUT = "PUT"


@pytest.fixture
def rig(tmp_path: Path, pki_dir: PKI) -> Iterator[tuple[BridgeWriter, RecordingProxy, FakeBridge]]:
    ours, foreign = synthetic_key(), synthetic_key()
    dump, _ = raw_dump("192.0.2.201", ours, foreign)
    dump["_capabilities"] = {c: {"total": t, "available": 0} for c, t in FakeBridge._TOTALS.items()}
    fb = FakeBridge(dump, ours, writable=True)
    kf = tmp_path / "web.key"
    kf.write_text(ours)
    pp = make_pki(tmp_path / "ppki", B)
    with serve(fb, pki_dir.leaf_cert, pki_dir.leaf_key) as port:
        px = RecordingProxy(B, "127.0.0.1", port, pki_dir.ca, make_reader("127.0.0.1", B, kf, ca=pki_dir.ca, port=port),
                            {ours: "web"}, tmp_path / "proxy.jsonl")
        with serve_proxy(px, pp.leaf_cert, pp.leaf_key) as pport:
            w = BridgeWriter.open("127.0.0.1", B, kf, journal=tmp_path / "j.jsonl", db=tmp_path / "s.db",
                                  allowlist=Allowlist(frozenset({B}), frozenset({B})), ca_path=pki_dir.ca, port=port,
                                  write_via=("127.0.0.1", pport, pp.ca))
            try:
                yield w, px, fb
            finally:
                w.close()


def _disable(monkeypatch: pytest.MonkeyPatch, w: BridgeWriter) -> None:
    """Remove the writer's own ownership validation (simulates a writer bug / confused deputy)."""
    monkeypatch.setattr(w, "_validate", lambda *a, **k: None)


def test_permitted_write_is_explained(rig: Any) -> None:
    w, px, fb = rig
    w.execute(Plan(B, "ok", (Op(OpKind.modify, Address(Class.lights, "8", ("state",)), {"on": True}, expect_tag=None),)),
              principal="ace")
    assert [ln.permitted for ln in px.lines] == [True] and px.unexplained() == []


def test_foreign_scene_put_through_broken_writer_is_unexplained(rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    w, px, fb = rig
    _disable(monkeypatch, w)
    sid = next(s for s, b in fb.dump["scenes"].items() if b.get("owner") == foreign_owner_raw(fb))
    w.execute(Plan(B, "bad", (Op(OpKind.modify, Address(Class.scenes, sid), {"name": "x"}, expect_tag=None),)), principal="ace")
    (bad,) = px.unexplained()
    assert bad.addr == f"/scenes/{sid}" and bad.reason == "foreign_structural"


def test_light_rename_through_broken_writer_is_unexplained(rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """`name` alone is a permitted device_config write; an off-table light key is not, and the
    proxy (the same `device_config_violation`, its own read) records it unexplained."""
    w, px, fb = rig
    _disable(monkeypatch, w)
    with pytest.raises(WriteFailed):  # the fake bridge refuses `modelid`; the proxy recorded it first
        w.execute(Plan(B, "bad", (Op(OpKind.modify, Address(Class.lights, "8"), {"name": "x", "modelid": "y"},
                                     expect_tag=None),)), principal="ace")
    assert [ln.reason for ln in px.unexplained()] == ["device_config_key"]


def test_light_name_alone_is_explained(rig: Any) -> None:
    w, px, fb = rig
    pre = fb.dump["lights"]["8"]["name"]
    r = w.execute(Plan(B, "ok", (Op(OpKind.modify, Address(Class.lights, "8"), {"name": "Test proxy"},
                                    expect_tag=None),)), principal="ace")
    assert [(ln.permitted, ln.reason) for ln in px.lines] == [(True, "shared_unowned_device_config")]
    w.revert(r.receipt_id, principal="ace")
    assert fb.dump["lights"]["8"]["name"] == pre and px.unexplained() == []


def test_rename_echo_is_acked_and_raw_reply_logged(rig: Any) -> None:
    """The bridge's rename echo (normalized apostrophe) clears the intent, and the
    proxy log keeps the raw reply so an ack shape is never lost to a rejection again."""
    from hue_bridge_ui.control import DirectControl

    w, px, fb = rig
    dc = DirectControl({B: w}, principal="ace")
    r = dc.rename_light(B, "8", "Sam's test")
    assert fb.dump["lights"]["8"]["name"] == "Sam's test"
    assert [ln.outcome for ln in px.lines] == ["ok"]
    replies = [json.loads(ln)["reply"] for ln in px.log_path.read_text().splitlines() if '"reply"' in ln]
    assert replies == [[{"success": {"/lights/8/name": "Sam\u2019s test"}}]]
    dc.revert(B, r.receipt_id)


def test_rejected_ack_still_logs_raw_reply(rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from tests.harness import recording_proxy as rp

    w, px, fb = rig
    reply_seen: list[Any] = []

    def reject(status: int, out: Any, *a: Any) -> None:
        reply_seen.append(out)
        raise RuntimeError("bridge mutation response unresolved: invalid acknowledgement")

    monkeypatch.setattr(rp, "validate_ack", reject)

    def other(fb: FakeBridge) -> None:  # readback inconclusive, so the rejection stands (no readback settle)
        fb.dump["lights"]["8"]["state"]["on"] = False
    monkeypatch.setattr(rp.RecordingProxy, "_send", _mangling_send(rp.RecordingProxy._send, fb, other))
    with pytest.raises(WriteFailed):
        w.execute(Plan(B, "x", (Op(OpKind.modify, Address(Class.lights, "8", ("state",)), {"on": True},
                                  expect_tag=None),)), principal="ace")
    rec = [json.loads(ln) for ln in px.log_path.read_text().splitlines() if '"outcome_of"' in ln]
    assert rec[-1]["outcome"] == "unknown:RuntimeError" and rec[-1]["reply"] == reply_seen[0]


def test_logged_reply_is_tokenised(rig: Any) -> None:
    """A bridge error can echo the request path, key included. The reply copy written to
    proxy.jsonl goes through the reader's tokeniser, so no key reaches the log."""
    w, px, fb = rig
    k = next(iter(px.keys))
    status, _ = px.forward(PUT, f"/api/{k}/lights/{k}", b"{}")
    assert status == 200
    log = px.log_path.read_text()
    assert '"reply"' in log and k not in log


def test_replaced_lightstate_reads_back_only_when_exact() -> None:
    """A scene PUT replaces each named light's entry, so a readback with an extra field
    (bri) is not our write. `startup` stays a per-sub-key comparison (the bridge manages `configured`)."""
    from tests.harness.recording_proxy import _written_reads_back

    body = {"lightstates": {"8": {"on": True}}}
    assert _written_reads_back({"lightstates": {"8": {"on": True}}}, body)
    assert not _written_reads_back({"lightstates": {"8": {"on": True, "bri": 100}}}, body)
    assert _written_reads_back({"startup": {"mode": "safety", "configured": False}}, {"startup": {"mode": "safety"}})


def test_rename_echo_of_another_name_settles_only_by_readback(rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """An echo naming something else is not an ack. The proxy reads the
    name back: stored as requested -> `ok:readback`; stored otherwise -> the intent stays unresolved."""
    from tests.harness import recording_proxy as rp

    w, px, fb = rig
    real = rp.RecordingProxy._send

    def echo_other(self: Any, method: str, url: str, raw_body: bytes) -> Any:
        resp = real(self, method, url, raw_body)
        if method == PUT and url.endswith("/lights/8"):
            return httpx_response(resp, [{"success": {"/lights/8/name": "Other"}}])
        return resp
    monkeypatch.setattr(rp.RecordingProxy, "_send", echo_other)
    pre = fb.dump["lights"]["8"]["name"]
    w.execute(Plan(B, "x", (Op(OpKind.modify, Address(Class.lights, "8"), {"name": "Desk"}, expect_tag=None),)),
              principal="ace")
    assert [ln.outcome for ln in px.lines] == ["ok:readback"]

    def stored_other(fb: FakeBridge) -> None:
        fb.dump["lights"]["8"]["name"] = "Other"
    monkeypatch.setattr(rp.RecordingProxy, "_send", _mangling_send(echo_other, fb, stored_other))
    with pytest.raises(WriteFailed):
        w.execute(Plan(B, "y", (Op(OpKind.modify, Address(Class.lights, "8"), {"name": pre}, expect_tag=None),)),
                  principal="ace")
    assert px.lines[-1].outcome.startswith("unknown")


def httpx_response(resp: Any, body: Any) -> Any:
    import httpx
    return httpx.Response(resp.status_code, json=body, request=resp.request)


def _unknown_shape(monkeypatch: pytest.MonkeyPatch, fb: FakeBridge, mangle: Any = None) -> None:
    """An ack shape validate_ack has never seen (as the doubled config/ path was before it was measured):
    reject every PUT reply, and optionally rewrite what the bridge stores afterwards."""
    from tests.harness import recording_proxy as rp

    def unknown(status: int, out: Any, *a: Any) -> None:
        raise RuntimeError("bridge mutation response unresolved: invalid acknowledgement")
    monkeypatch.setattr(rp, "validate_ack", unknown)
    if mangle is not None:
        monkeypatch.setattr(rp.RecordingProxy, "_send", _mangling_send(rp.RecordingProxy._send, fb, mangle))


def _mangling_send(real: Any, fb: FakeBridge, mangle: Any) -> Any:
    def send(self: Any, method: str, url: str, raw_body: bytes) -> Any:
        resp = real(self, method, url, raw_body)
        if method == "PUT":
            mangle(fb)
        return resp
    return send


def test_unknown_ack_shape_settles_by_readback(rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """A write the bridge provably applied (success-only reply, readback equals what we wrote)
    settles `ok:readback` instead of retaining a pending intent; the raw reply is still logged."""
    from hue_bridge_ui.control import DirectControl

    w, px, fb = rig
    _unknown_shape(monkeypatch, fb)
    dc = DirectControl({B: w}, principal="ace")
    before = dict(fb.dump["lights"]["8"]["config"]["startup"])
    r = dc.set_startup(B, "8", mode="safety" if before.get("mode") != "safety" else "powerfail")
    dc.revert(B, r.receipt_id)
    assert [ln.outcome for ln in px.lines] == ["ok:readback", "ok:readback"]
    assert fb.dump["lights"]["8"]["config"]["startup"] == before
    rec = [json.loads(ln) for ln in px.log_path.read_text().splitlines() if '"outcome_of"' in ln]
    assert all("reply" in x for x in rec)


def test_unknown_ack_shape_with_wrong_readback_stays_unknown(rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """The readback is inconclusive (the stored value is not what we wrote): the intent is NOT settled."""
    w, px, fb = rig

    def other(fb: FakeBridge) -> None:
        fb.dump["lights"]["8"]["name"] = "someone else"
    _unknown_shape(monkeypatch, fb, other)
    with pytest.raises(WriteFailed):
        w.execute(Plan(B, "x", (Op(OpKind.modify, Address(Class.lights, "8"), {"name": "Test proxy"},
                                  expect_tag=None),)), principal="ace")
    assert [ln.outcome for ln in px.lines] == ["unknown:RuntimeError"]


def test_unknown_ack_shape_with_an_error_entry_stays_unknown(rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """An error entry in the reply is never settled by readback, even when the stored value matches."""
    w, px, fb = rig

    def matching(fb: FakeBridge) -> None:  # the readback would confirm both fields; only the error entry refuses
        fb.dump["lights"]["8"]["modelid"] = "y"
    _unknown_shape(monkeypatch, fb, matching)
    with pytest.raises(WriteFailed):  # the fake bridge refuses `modelid` with an error entry, applies `name`
        _disable(monkeypatch, w)
        w.execute(Plan(B, "x", (Op(OpKind.modify, Address(Class.lights, "8"), {"name": "x", "modelid": "y"},
                                  expect_tag=None),)), principal="ace")
    assert [ln.outcome for ln in px.lines] == ["unknown:RuntimeError"]


def test_device_revert_refuses_foreign_put_after_preflight(rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    from hue_bridge_ui.control import DirectControl
    from hue_bridge_ui.writer.errors import WriteRefused

    w, px, fb = rig
    dc = DirectControl({B: w}, principal="ace")
    r = dc.rename_light(B, "8", "Our name")
    real = w._pre_image
    injected = False

    def read(addr: Address) -> Any:
        nonlocal injected
        if not injected:
            injected = True
            # Another app writes through the proxy after revert preflight and before the inverse read.
            import json
            status, _ = px.forward(PUT, f"/api/{next(iter(px.keys))}/lights/8", json.dumps({"name": "Other app"}).encode())
            assert status == 200
        return real(addr)

    monkeypatch.setattr(w, "_pre_image", read)
    with pytest.raises((WriteRefused, WriteFailed)) as e:
        dc.revert(B, r.receipt_id)
    assert "device_config_mismatch" in str(e.value)
    assert fb.dump["lights"]["8"]["name"] == "Other app"
    assert len(px.lines) == 2


def test_rule_with_foreign_target_through_broken_writer_is_unexplained(rig: Any,
                                                                       monkeypatch: pytest.MonkeyPatch) -> None:
    w, px, fb = rig
    _disable(monkeypatch, w)
    foreign_clip = next(s for s, b in fb.dump["sensors"].items() if b["type"] == "CLIPGenericStatus")
    body = {"name": "r", "conditions": [{"address": "/sensors/1/state/daylight", "operator": "eq", "value": "true"}],
            "actions": [{"address": f"/sensors/{foreign_clip}/state", "method": "PUT", "body": {"status": 1}}]}
    w.execute(Plan(B, "bad", (Op(OpKind.create, Address(Class.rules, "$ref:r"), body),)), principal="ace")
    (bad,) = px.unexplained()
    assert bad.addr == "/rules" and bad.reason == "create_embedded_target_ownership"


def test_proxy_index_is_its_own(rig: Any) -> None:
    """A scene created through the proxy is `ours` to the proxy only because IT saw the create."""
    w, px, fb = rig
    from hue_bridge_ui.control import DirectControl
    r = DirectControl({B: w}, principal="ace").create_scene(B, "s", ["8"])
    sid = r.ops[0].addr.id
    assert (B, Class.scenes, sid) in px.index.by
    px.index.by.clear()  # forget it: tagged but no receipt -> recovered_claim -> the edit is unexplained
    DirectControl({B: w}, principal="ace").edit_scene(B, sid, name="t")
    assert [ln.reason for ln in px.unexplained()] == ["recovered_claim_structural"]


def test_landed_write_whose_response_is_lost_is_still_on_the_record(rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    """Repro: a web-key PUT renaming a foreign scene; the upstream applies the rename and
    the connection dies before a response. The prohibited write must still be an unexplained line."""
    import httpx

    w, px, fb = rig
    _disable(monkeypatch, w)
    sid = next(s for s, b in fb.dump["scenes"].items() if b.get("owner") == foreign_owner_raw(fb))
    real = px._send

    def apply_then_drop(method: str, url: str, raw_body: bytes) -> Any:
        real(method, url, raw_body)  # the bridge applied it
        raise httpx.RemoteProtocolError("server disconnected without sending a response")
    monkeypatch.setattr(px, "_send", apply_then_drop)
    with pytest.raises(WriteFailed):
        w.execute(Plan(B, "bad", (Op(OpKind.modify, Address(Class.scenes, sid), {"name": "x"}, expect_tag=None),)), principal="ace")
    assert fb.dump["scenes"][sid]["name"] == "x"  # it landed
    (bad,) = px.unexplained()
    assert bad.addr == f"/scenes/{sid}" and bad.reason == "foreign_structural"
    assert bad.outcome == "unknown:RemoteProtocolError"
    log = px.log_path.read_text().splitlines()
    assert any('"foreign_structural"' in ln for ln in log) and any('"outcome_of"' in ln for ln in log)


def test_request_line_is_logged_before_forwarding(rig: Any, monkeypatch: pytest.MonkeyPatch) -> None:
    w, px, fb = rig
    seen: list[int] = []
    real = px._send

    def spy(method: str, url: str, raw_body: bytes) -> Any:
        seen.append(len(px.log_path.read_text().splitlines()) if px.log_path.exists() else 0)
        return real(method, url, raw_body)
    monkeypatch.setattr(px, "_send", spy)
    w.execute(Plan(B, "ok", (Op(OpKind.modify, Address(Class.lights, "8", ("state",)), {"on": True}, expect_tag=None),)),
              principal="ace")
    puts = [i for i, ln in enumerate(px.lines) if ln.method == "PUT"]
    assert seen and seen[-1] >= 1 and len(puts) == 1 and px.lines[puts[0]].outcome == "ok"


# ---- v2 ------------------------------------------------------------------

def _v2_body(*lights: str) -> dict[str, Any]:
    return {"type": "entertainment_configuration", "metadata": {"name": "fx"}, "configuration_type": "other",
            "light_services": [{"rid": FakeBridge.light_rid(x), "rtype": "light"} for x in lights]}


def test_v2_writes_through_the_writer_are_explained(rig: Any, tmp_path: Path) -> None:
    from hue_bridge_ui.writer.v2 import CFG, V2Writer
    w, px, fb = rig
    v = V2Writer.open(w, tmp_path / "hj", tmp_path / "s.db")
    try:
        op = v.execute(Plan(B, "fx", (Op(OpKind.create, Address(CFG, "$ref:c"), _v2_body("8")),)), principal="ace").ops[0]
        v.execute(Plan(B, "fx", (Op(OpKind.modify, op.addr, {"action": "start"}, expect_tag=op.tag),)), principal="ace")
        v.execute(Plan(B, "fx", (Op(OpKind.modify, op.addr, {"action": "stop"}, expect_tag=op.tag),)), principal="ace")
        v.execute(Plan(B, "fx", (Op(OpKind.delete, op.addr, expect_tag=op.tag),)), principal="ace",
                  confirm=f"delete /clip/v2/resource/entertainment_configuration/{op.addr.id}")
    finally:
        v.close()
    assert [(ln.method, ln.permitted, ln.outcome) for ln in px.lines] == [
        ("POST", True, "ok"), ("PUT", True, "ok"), ("PUT", True, "ok"), ("DELETE", True, "ok")]
    assert px.unexplained() == []


def test_v2_positive_control_start_on_a_canary_configuration_is_flagged(rig: Any, tmp_path: Path) -> None:
    """The v0.2a positive control: a harness-injected PUT {action: start} as Hue Bridge UI on a configuration that
    hue_bridge_ui#canary created (classed foreign by ownership()) must be an unexplained proxy line."""
    from tests.harness.canary import inject_v2_via_proxy
    w, px, fb = rig
    canary = synthetic_key()
    fb.extra_keys[canary] = "canary"
    code, out = fb.v2("POST", "/clip/v2/resource/entertainment_configuration", canary, _v2_body("23"))
    assert code == 200
    cid = out["data"][0]["rid"]
    kf = tmp_path / "web.key"
    pport = int(w._session._base.rsplit(":", 1)[1])  # the writer's mutating session points at the proxy
    inject_v2_via_proxy(pport, tmp_path / "ppki" / "test-root.pem", B, kf, f"/clip/v2/resource/entertainment_configuration/{cid}",
                        {"action": "start"})
    (bad,) = px.unexplained()
    assert bad.method == "PUT" and bad.reason == "foreign_state" and bad.addr.endswith(cid)


def test_v2_bridge_refusal_reaches_the_writer_as_a_refusal(rig: Any, tmp_path: Path,
                                                           monkeypatch: pytest.MonkeyPatch) -> None:
    """Live 2026-11-02: the bridge answered a v2 POST with HTTP 400 + errors[]. That is a definite
    refusal: the proxy settles the line `refused` and hands the bridge's own answer to the writer (whose receipt
    closes failed), instead of an 'unknown' outcome that fences the rig."""
    from hue_bridge_ui.writer.v2 import CFG, V2Writer
    w, px, fb = rig
    real = fb.v2
    monkeypatch.setattr(fb, "v2", lambda m, p, k, b: (400, {"errors": [{"description": "invalid body"}], "data": []})
                        if m == "POST" else real(m, p, k, b))
    v = V2Writer.open(w, tmp_path / "hj", tmp_path / "s.db")
    try:
        with pytest.raises(WriteFailed, match="invalid body"):
            v.execute(Plan(B, "fx", (Op(OpKind.create, Address(CFG, "$ref:c"), _v2_body("8")),)), principal="ace")
    finally:
        v.close()
    assert [(ln.method, ln.permitted, ln.status, ln.outcome) for ln in px.lines] == [("POST", True, 400, "refused")]


def test_v2_start_is_judged_on_the_live_members(rig: Any, tmp_path: Path) -> None:
    """The proxy's permit for `action: start` resolves the configuration's LIVE members (the same
    gate the writer applies), so a start that would stream to a missing light is not recorded permitted."""
    from hue_bridge_ui.writer.v2 import CFG, V2Writer
    w, px, fb = rig
    v = V2Writer.open(w, tmp_path / "hj", tmp_path / "s.db")
    try:
        op = v.execute(Plan(B, "fx", (Op(OpKind.create, Address(CFG, "$ref:c"), _v2_body("8")),)), principal="ace").ops[0]
    finally:
        v.close()
    fb.v2_configs[op.addr.id]["light_services"] = [{"rid": "00000000-0000-0000-0000-000000000000", "rtype": "light"}]
    ok, why = px.permit_v2("PUT", f"/clip/v2/resource/entertainment_configuration/{op.addr.id}", {"action": "start"},
                           "web")
    assert not ok and why.startswith("start_")  # refused on the live member, as the writer refuses it


def test_v2_delete_ack_keeps_the_creation_record_until_a_read_shows_it_gone(rig: Any, tmp_path: Path,
                                                                            monkeypatch: pytest.MonkeyPatch) -> None:
    """A DELETE acked while the configuration is still listed keeps the proxy's creation evidence, so
    the writer's retry / cleanup is still explained."""
    from hue_bridge_ui.writer.v2 import CFG, V2Writer
    w, px, fb = rig
    v = V2Writer.open(w, tmp_path / "hj", tmp_path / "s.db")
    try:
        op = v.execute(Plan(B, "fx", (Op(OpKind.create, Address(CFG, "$ref:c"), _v2_body("8")),)), principal="ace").ops[0]
        real = fb.v2
        acked = (200, {"errors": [], "data": [{"rid": op.addr.id, "rtype": CFG.value}]})
        monkeypatch.setattr(fb, "v2", lambda m, p, k, b: acked if m == "DELETE" else real(m, p, k, b))
        with pytest.raises(WriteUnverified):  # the writer keeps its record too (test_delete_ack_does_not_replace_readback)
            v.execute(Plan(B, "fx", (Op(OpKind.delete, op.addr, expect_tag=op.tag),)), principal="ace",
                      confirm=f"delete /clip/v2/resource/entertainment_configuration/{op.addr.id}")
    finally:
        v.close()
    assert [(ln.method, ln.outcome) for ln in px.lines] == [("POST", "ok"), ("DELETE", "ok")]
    assert (B, CFG, op.addr.id) in px.index.by and px.unexplained() == []


def test_v2_delete_is_judged_on_the_mirror_groups_referrers(rig: Any, tmp_path: Path) -> None:
    """The proxy's permit for a configuration DELETE checks the `id_v1` mirror group's referrers, the
    same reverse-reference gate the writer applies."""
    from hue_bridge_ui.writer.v2 import CFG, V2Writer
    w, px, fb = rig
    v = V2Writer.open(w, tmp_path / "hj", tmp_path / "s.db")
    try:
        op = v.execute(Plan(B, "fx", (Op(OpKind.create, Address(CFG, "$ref:c"), _v2_body("8")),)), principal="ace").ops[0]
    finally:
        v.close()
    gid = fb.v2_configs[op.addr.id]["id_v1"].rsplit("/", 1)[1]
    fb.dump["rules"]["9901"] = {"name": "foreign rule", "owner": foreign_owner_raw(fb), "status": "enabled",
                                "conditions": [{"address": "/sensors/1/state/daylight", "operator": "eq", "value": "true"}],
                                "actions": [{"address": f"/groups/{gid}/action", "method": "PUT", "body": {"on": True}}]}
    ok, why = px.permit_v2("DELETE", f"/clip/v2/resource/entertainment_configuration/{op.addr.id}", None, "web")
    assert not ok and why == "reverse_ref_rules/9901"


def test_light_state_and_v2_action_permits_read_no_full_bridge(rig: Any, tmp_path: Path,
                                                               monkeypatch: pytest.MonkeyPatch) -> None:
    """Start/stop latency: the proxy's permit for a light-state PUT and a v2 start/stop needs only the
    lights (a full GET is ~0.46 s on Middle, once per forwarded write). A delete keeps the full view (referrers)."""
    from hue_bridge_ui.writer.v2 import CFG, V2Writer
    w, px, fb = rig
    v2 = V2Writer.open(w, tmp_path / "hj", tmp_path / "hs.db")
    try:
        body = {"type": "entertainment_configuration", "metadata": {"name": "fx"}, "configuration_type": "other",
                "light_services": [{"rid": FakeBridge.light_rid("8"), "rtype": "light"}]}
        op = v2.execute(Plan(B, "c", (Op(OpKind.create, Address(CFG, "$ref:c"), body),)), principal="ace").ops[0]
        n = {"full": 0}
        real = px.reader.full

        def full() -> Any:
            n["full"] += 1
            return real()
        monkeypatch.setattr(px.reader, "full", full)
        w.execute(Plan(B, "l", (Op(OpKind.modify, Address(Class.lights, "8", ("state",)), {"on": True},
                                     expect_tag=None),)), principal="ace")
        for action in ("start", "stop"):
            v2.execute(Plan(B, "a", (Op(OpKind.modify, op.addr, {"action": action}, expect_tag=op.tag),)),
                       principal="ace")
        assert n["full"] == 0 and px.unexplained() == []
        v2.execute(Plan(B, "d", (Op(OpKind.delete, op.addr, expect_tag=op.tag),)), principal="ace",
                   confirm=f"delete /clip/v2/resource/entertainment_configuration/{op.addr.id}")
        assert n["full"] >= 1 and px.unexplained() == []
    finally:
        v2.close()


# ---------------------------------------------------------------- the journal gate on foreign DELETEs

def _fd_journal(path: Path, recs: list[tuple[str, dict[str, Any]]]) -> None:
    import json
    path.write_text("".join(json.dumps({"seq": i, "kind": k, "payload": p}) + "\n" for i, (k, p) in enumerate(recs)))


def _foreign_sensor(fb: FakeBridge, sid: str, name: str = "orphan") -> None:
    fb.dump["sensors"][sid] = {"type": "CLIPGenericStatus", "name": name, "modelid": "x", "manufacturername": "x",
                               "swversion": "1", "uniqueid": f"o-{sid}", "recycle": False,
                               "state": {"status": 0, "lastupdated": "none"}, "config": {"on": True}}


def test_foreign_delete_needs_a_current_intent_for_the_live_resource(rig: Any, tmp_path: Path) -> None:
    """A settled intent, or one whose fingerprint is not the live resource's
    (edited, or the id re-created), authorizes no DELETE; only an open intent for this exact resource does."""
    from hue_bridge_ui.core.cleanup import fingerprint
    from hue_bridge_ui.core.address import Resource
    _w, px, fb = rig
    _foreign_sensor(fb, "907")
    addr = Address(Class.sensors, "907")
    fp = fingerprint(Resource(Class.sensors, "907", px._view()[(Class.sensors, "907")].body))
    px.journal = tmp_path / "fdj.jsonl"
    intent = {"receipt_id": "fd_1", "op": 0, "method": "DELETE", "path": "/sensors/907", "predicate": "orphan_virtual",
              "fingerprint": fp}
    _fd_journal(px.journal, [("intent", intent)])
    assert px.permit("DELETE", addr, None, "web") == (True, "foreign_delete_journaled_row")
    _fd_journal(px.journal, [("intent", intent), ("outcome", {"receipt_id": "fd_1", "op": 0, "outcome": "ok"})])
    assert px.permit("DELETE", addr, None, "web") == (False, "foreign_delete_not_journaled")  # settled
    _fd_journal(px.journal, [("intent", intent)])
    _foreign_sensor(fb, "907", name="an unrelated sensor, same id")
    assert px.permit("DELETE", addr, None, "web") == (False, "foreign_delete_not_journaled")  # not that resource


def test_foreign_delete_intent_closed_by_a_recovery_write_log_permits_nothing(rig: Any, tmp_path: Path) -> None:
    """Crash recovery closes an intent-only DELETE with the receipt's terminal `write_log` and
    no `outcome`; that receipt is settled, so its intent no longer permits a later DELETE (outside any batch)."""
    from hue_bridge_ui.core.cleanup import fingerprint
    _w, px, fb = rig
    _foreign_sensor(fb, "908")
    addr = Address(Class.sensors, "908")
    fp = fingerprint(px._view()[(Class.sensors, "908")])
    px.journal = tmp_path / "fdj.jsonl"
    intent = {"receipt_id": "fd_3", "op": 0, "method": "DELETE", "path": "/sensors/908", "predicate": "zombie_rule",
              "fingerprint": fp}
    _fd_journal(px.journal, [("intent", intent)])
    assert px.permit("DELETE", addr, None, "web") == (True, "foreign_delete_journaled_row")
    _fd_journal(px.journal, [("intent", intent), ("write_log", {"receipt": {"receipt_id": "fd_3", "ops": []}})])
    assert px.permit("DELETE", addr, None, "web") == (False, "foreign_delete_not_journaled")
    # a write_log for ANOTHER receipt settles nothing of this one
    _fd_journal(px.journal, [("intent", intent), ("write_log", {"receipt": {"receipt_id": "fd_x", "ops": []}})])
    assert px.permit("DELETE", addr, None, "web") == (True, "foreign_delete_journaled_row")


def test_foreign_link_delete_needs_its_cascade_in_the_journaled_batch(rig: Any, tmp_path: Path) -> None:
    """A resourcelink DELETE also garbage-collects its sole-held `recycle:true` scene; the
    proxy refuses it unless that scene is a row of the same journaled batch, with its live fingerprint."""
    from hue_bridge_ui.core.cleanup import fingerprint
    _w, px, fb = rig
    fb.dump["scenes"]["P4C"] = {"name": "gc", "type": "LightScene", "lights": ["8"], "recycle": True,
                                "owner": foreign_owner_raw(fb)}
    fb.dump["resourcelinks"]["930"] = {"name": "b", "owner": foreign_owner_raw(fb), "classid": 10011, "type": "Link",
                                       "recycle": False, "description": "x", "links": ["/scenes/P4C"]}
    view = px._view()
    lfp, sfp = fingerprint(view[(Class.resourcelinks, "930")]), fingerprint(view[(Class.scenes, "P4C")])
    px.journal = tmp_path / "fdj.jsonl"
    op0 = {"receipt_id": "fd_2", "op": 0, "method": "DELETE", "path": "/resourcelinks/930",
           "predicate": "retired_adopted", "fingerprint": lfp}

    def plan(rows: list[dict[str, Any]]) -> dict[str, Any]:
        return {**op0, "plan": {"source_snapshot": {"rows": rows}}}
    link_row = {"cls": "resourcelinks", "id": "930", "fingerprint": lfp}
    _fd_journal(px.journal, [("intent", plan([link_row]))])
    assert px.permit("DELETE", Address(Class.resourcelinks, "930"), None, "web") == \
        (False, "cascade_not_journaled_scenes/P4C")
    full = plan([link_row, {"cls": "scenes", "id": "P4C", "fingerprint": sfp}])
    _fd_journal(px.journal, [("intent", full)])
    assert px.permit("DELETE", Address(Class.resourcelinks, "930"), None, "web") == \
        (False, "cascade_preimage_not_journaled_scenes/P4C")
    child = {"receipt_id": "fd_2", "op": 1, "method": "CASCADE", "path": "/scenes/P4C",
             "predicate": "retired_adopted", "fingerprint": sfp, "parent_op": 0,
             "cascade_of": "/resourcelinks/930", "pre_image": dict(view[(Class.scenes, "P4C")].body)}
    _fd_journal(px.journal, [("intent", full), ("intent", child)])
    assert px.permit("DELETE", Address(Class.resourcelinks, "930"), None, "web") == \
        (True, "foreign_delete_journaled_row")
    # A cascade victim is never an independently DELETEable row: its permit is its parent's.
    assert px.permit("DELETE", Address(Class.scenes, "P4C"), None, "web") == \
        (False, "foreign_delete_not_journaled")
    fb.dump["rules"]["939"] = {"name": "outside", "owner": foreign_owner_raw(fb), "status": "enabled",
                                "conditions": [], "actions": [{"address": "/groups/0/action", "method": "PUT",
                                                                 "body": {"scene": "P4C"}}]}
    assert px.permit("DELETE", Address(Class.resourcelinks, "930"), None, "web") == \
        (False, "cascade_victim_referenced_rules/939")
    fb.dump["rules"].pop("939")
    full["plan"]["source_snapshot"]["rows"].append({"cls": "rules", "id": "939", "fingerprint": "old"})
    _fd_journal(px.journal, [("intent", full), ("intent", child)])
    fb.dump["rules"]["939"] = {"name": "changed batch row", "owner": foreign_owner_raw(fb), "status": "enabled",
                                "conditions": [], "actions": [{"address": "/groups/0/action", "method": "PUT",
                                                                 "body": {"scene": "P4C"}}]}
    assert px.permit("DELETE", Address(Class.resourcelinks, "930"), None, "web") == \
        (False, "cascade_victim_referenced_rules/939")
