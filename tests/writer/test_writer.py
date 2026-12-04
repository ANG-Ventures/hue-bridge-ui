"""BridgeWriter: execute → receipt → revert → full-bridge diff 0; the write matrix; refusals."""

from __future__ import annotations

import json
from typing import Any

import pytest

from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpKind, OpOutcome
from hue_bridge_ui.writer.errors import Code, WriteFailed, WriteRefused, WriteUnverified
from hue_bridge_ui.writer.writer import Op, Plan, light_signature, restore_state
from tests.conftest import live_tag
from tests.writer.conftest import WRig

B = "EC5EEDFFFEAF55DC"
LIGHT = "8"  # the test light (Sam's Closet Light), group 82


def dc(r: WRig) -> DirectControl:
    return DirectControl({B: r.w}, principal="ace")


def _diff(a: Any, b: Any, path: str = "") -> list[str]:
    if isinstance(a, dict) and isinstance(b, dict):
        out = []
        for k in sorted(set(a) | set(b)):
            out += _diff(a.get(k, "<absent>"), b.get(k, "<absent>"), f"{path}.{k}" if path else k)
        return out
    return [] if a == b else [path]


def _no_volatile(d: list[str]) -> list[str]:
    # bridge-maintained timestamps a real write bumps; never structure
    return [p for p in d if not p.endswith((".lastupdated", ".version", ".state.lastupdated"))]


# ---- direct control: state writes on shared lights/groups ------------------------------------

def test_light_state_write_then_revert_restores_exactly(wrig: WRig) -> None:
    before = wrig.structure()
    r = dc(wrig).set_light(B, LIGHT, on=True, bri=77, xy=(0.3, 0.3), transitiontime=0)
    assert r.principal == "ace" and len(r.ops) == 1 and r.ops[0].outcome is OpOutcome.ok
    assert wrig.fb.dump["lights"][LIGHT]["state"]["bri"] == 77
    rev = dc(wrig).revert(B, r.receipt_id)
    assert rev.automation_id == f"revert:{r.receipt_id}"
    assert before["lights"][LIGHT]["state"] == light_signature(wrig.fb.dump["lights"][LIGHT]["state"])
    assert _no_volatile(_diff(before, wrig.structure())) == []


def test_group_action_revert_restores_every_member(wrig: WRig) -> None:
    lights = wrig.fb.dump["lights"]
    gid = next(g for g, b in wrig.fb.dump["groups"].items() if len(b.get("lights", [])) >= 2
               and all("ct" in lights[i]["state"] for i in b["lights"]))
    before = wrig.structure()
    r = dc(wrig).set_group(B, gid, on=True, bri=200, ct=300)
    members = wrig.fb.dump["groups"][gid]["lights"]
    assert all(lights[lid]["state"]["bri"] == 200 for lid in members)
    assert _diff(before["lights"], wrig.structure()["lights"])  # the write really changed members
    dc(wrig).revert(B, r.receipt_id)
    assert _no_volatile(_diff(before, wrig.structure())) == []


def test_restore_state_is_one_body_with_on_last() -> None:
    # measured live on light 8: {bri, ct, xy, on:false} in ONE PUT restores an off light exactly
    assert restore_state({"on": False, "bri": 254, "colormode": "xy", "xy": [0.448, 0.4047], "ct": 350}) == \
        {"bri": 254, "ct": 350, "xy": [0.448, 0.4047], "on": False, "transitiontime": 0}
    assert restore_state({"on": True, "bri": 10, "colormode": "ct", "ct": 300, "xy": [0.4, 0.4]}) == \
        {"bri": 10, "ct": 300, "on": True, "transitiontime": 0}
    assert restore_state({"on": True, "bri": 9, "colormode": "hs", "hue": 5, "sat": 6}) == \
        {"bri": 9, "hue": 5, "sat": 6, "on": True, "transitiontime": 0}
    assert restore_state({"on": False}) == {"on": False, "transitiontime": 0}  # an on/off plug


def test_light_signature_sees_off_light_colour() -> None:
    a = {"on": False, "bri": 254, "colormode": "xy", "xy": [0.448, 0.4047], "ct": 350}
    assert light_signature(a) != light_signature({**a, "ct": 366})  # off is NOT a wildcard any more
    assert light_signature(a) != light_signature({**a, "bri": 1})


def test_light_signature_ignores_derived_hue_sat_in_xy_mode() -> None:
    # measured on a bridge light 8: after an exact xy restore the bridge reports path-dependent hue/sat
    a = {"on": False, "bri": 254, "colormode": "xy", "xy": [0.448, 0.4047], "ct": 350, "hue": 8304, "sat": 121}
    assert light_signature(a) == light_signature({**a, "hue": 7389, "sat": 189})
    assert light_signature(a) != light_signature({**a, "xy": [0.4481, 0.4047]})
    hs = {"on": True, "bri": 9, "colormode": "hs", "hue": 5, "sat": 6, "xy": [0.1, 0.1]}
    assert light_signature(hs) != light_signature({**hs, "sat": 7})  # in hs mode they are the set colour
    assert light_signature(hs) == light_signature({**hs, "xy": [0.2, 0.2]})


# ---- scenes we own: create → recall → edit → revert --------------------------------------------

def test_scene_create_recall_edit_then_revert_all_is_diff_zero(wrig: WRig) -> None:
    before = wrig.structure()
    c = dc(wrig)
    created = c.create_scene(B, "Hue Bridge UI test scene", [LIGHT],
                             {LIGHT: {"on": True, "bri": 120, "xy": [0.5, 0.4]}})
    sid = created.ops[0].addr.id
    assert created.ops[0].kind is OpKind.create
    scene = wrig.fb.dump["scenes"][sid]
    assert scene["appdata"]["version"] == 1 and scene["appdata"]["data"].startswith("ha:")
    assert scene["owner"] == wrig.ours  # bridge stamps the creating key; tokenised to key:web by the client
    recall = c.recall_scene(B, "82", sid)
    assert wrig.fb.dump["lights"][LIGHT]["state"]["bri"] == 120
    edit = c.edit_scene(B, sid, name="renamed", lightstates={LIGHT: {"on": True, "bri": 50, "xy": [0.5, 0.4]}})
    assert wrig.fb.dump["scenes"][sid]["name"] == "renamed"
    # revert newest first (each receipt is its own unit)
    c.revert(B, edit.receipt_id)
    assert wrig.fb.dump["scenes"][sid]["name"] == "Hue Bridge UI test scene"
    assert wrig.fb.lightstates[sid][LIGHT]["bri"] == 120
    c.revert(B, recall.receipt_id)
    c.revert(B, created.receipt_id)
    assert sid not in wrig.fb.dump["scenes"]
    assert _no_volatile(_diff(before, wrig.structure())) == []


# ---- the write matrix: {create, modify} × {rule, CLIP sensor, scene} → revert → diff 0 ----------

def _rule_body(sensor: str) -> dict[str, Any]:
    return {"name": "Hue Bridge UI rule", "status": "enabled",
            "conditions": [{"address": f"/sensors/{sensor}/state/status", "operator": "eq", "value": "1"}],
            "actions": [{"address": f"/lights/{LIGHT}/state", "method": "PUT", "body": {"on": True}}]}


def _sensor_body() -> dict[str, Any]:
    return {"name": "Hue Bridge UI memory", "type": "CLIPGenericStatus", "modelid": "HUE_BRIDGE_UI", "swversion": "1.0",
            "uniqueid": "hue-bridge-ui-mem-1", "manufacturername": "hue_bridge_ui", "state": {"status": 0}}


@pytest.mark.parametrize("cls", ["rule", "sensor", "scene"])
def test_matrix_create_modify_revert_diff_zero(wrig: WRig, cls: str) -> None:
    before = wrig.structure()
    w = wrig.w
    if cls == "sensor":
        ops = [Op(OpKind.create, Address(Class.sensors, "$ref:mem"), _sensor_body())]
    elif cls == "scene":
        ops = [Op(OpKind.create, Address(Class.scenes, "$ref:sc"),
                  {"name": "m", "lights": [LIGHT], "type": "LightScene"})]
    else:  # a rule whose trigger is our own sensor created in the same plan ($ref)
        ops = [Op(OpKind.create, Address(Class.sensors, "$ref:mem"), _sensor_body()),
               Op(OpKind.create, Address(Class.rules, "$ref:rule"), _rule_body("$ref:mem"))]
    created = w.execute(Plan(B, f"matrix:{cls}", tuple(ops)), principal="ace")
    new = created.ops[-1].addr
    mod_body = {"name": "modified"} if cls != "rule" else {"status": "disabled"}
    modified = w.execute(Plan(B, f"matrix:{cls}:mod", (Op(OpKind.modify, new, mod_body, expect_tag=live_tag(wrig.fb, new.cls, new.id)),)), principal="ace")
    assert modified.ops[0].outcome is OpOutcome.ok
    if cls == "rule":
        assert wrig.fb.dump["rules"][new.id]["status"] == "disabled"
    if cls == "sensor":
        post = created.ops[-1].post_image
        assert post is not None  # our tag survives a rename (the writer re-places it)
        assert wrig.fb.dump[new.cls.value][new.id]["name"] == "modified " + str(post["name"])[-9:]
    w.revert(modified.receipt_id, principal="ace")
    w.revert(created.receipt_id, principal="ace")
    assert _no_volatile(_diff(before, wrig.structure())) == []


@pytest.mark.parametrize("cls", [Class.schedules, Class.resourcelinks])
def test_schedule_and_resourcelink_authoring_refused(wrig: WRig, cls: Class) -> None:
    with pytest.raises(WriteRefused) as e:
        wrig.w.execute(Plan(B, "x", (Op(OpKind.create, Address(cls, "$ref:x"), {"name": "x"}),)), principal="ace")
    assert e.value.code is Code.SHAPE
    assert not wrig.fb.writes


# ---- revert is all-or-refuse ----------------------------------------------------------------

def test_revert_op_2_of_3_diverged_refused_and_bridge_unchanged(wrig: WRig) -> None:
    c = dc(wrig)
    s1 = c.create_scene(B, "s1", [LIGHT]).ops[0].addr.id
    s2 = c.create_scene(B, "s2", [LIGHT]).ops[0].addr.id
    s3 = c.create_scene(B, "s3", [LIGHT]).ops[0].addr.id
    three = wrig.w.execute(Plan(B, "three", tuple(Op(OpKind.modify, Address(Class.scenes, s), {"name": f"{s}-n"}, expect_tag=live_tag(wrig.fb, Class.scenes, s))
                                                  for s in (s1, s2, s3))), principal="ace")
    wrig.fb.dump["scenes"][s2]["name"] = "someone else"  # op 2 of 3 diverges out of band
    pre_revert = wrig.structure()
    n_writes = len(wrig.fb.writes)
    with pytest.raises(WriteRefused) as e:
        c.revert(B, three.receipt_id)
    assert e.value.code is Code.DIVERGED and f"/scenes/{s2}" in e.value.detail
    assert len(wrig.fb.writes) == n_writes  # nothing sent
    assert _diff(pre_revert, wrig.structure()) == []


def test_revert_force_needs_typed_confirmation_then_reverts(wrig: WRig) -> None:
    c = dc(wrig)
    sid = c.create_scene(B, "f", [LIGHT]).ops[0].addr.id
    r = c.edit_scene(B, sid, name="f2")
    wrig.fb.dump["scenes"][sid]["name"] = "drift"
    with pytest.raises(WriteRefused) as e:
        wrig.w.revert(r.receipt_id, principal="ace", force=True)
    assert e.value.code is Code.CONFIRM
    wrig.w.revert(r.receipt_id, principal="ace", force=True, confirm=f"force {r.receipt_id}")
    assert wrig.fb.dump["scenes"][sid]["name"] == "f"


def test_delete_needs_typed_confirmation_and_is_not_revertible(wrig: WRig) -> None:
    c = dc(wrig)
    sid = c.create_scene(B, "d", [LIGHT]).ops[0].addr.id
    with pytest.raises(WriteRefused) as e:
        c.delete_scene(B, sid, confirm=None)
    assert e.value.code is Code.CONFIRM and sid in wrig.fb.dump["scenes"]
    d = c.delete_scene(B, sid, confirm=f"delete /scenes/{sid}")
    assert sid not in wrig.fb.dump["scenes"]
    with pytest.raises(WriteRefused) as e2:
        c.revert(B, d.receipt_id)
    assert e2.value.code is Code.NOT_REVERTIBLE


def test_bridge_error_mid_plan_records_partial_receipt(wrig: WRig) -> None:
    wrig.fb.reject_next = lambda m, p, b: ([{"error": {"type": 7, "address": p, "description": "invalid"}}]
                                           if m == "POST" and p == "/rules" else None)
    ops = (Op(OpKind.create, Address(Class.sensors, "$ref:mem"), _sensor_body()),
           Op(OpKind.create, Address(Class.rules, "$ref:rule"), _rule_body("$ref:mem")))
    with pytest.raises(WriteFailed) as e:
        wrig.w.execute(Plan(B, "partial", ops), principal="ace")
    partial = wrig.w.store.get(e.value.receipt_id)
    assert partial is not None and [o.addr.cls for o in partial.ops] == [Class.sensors]
    wrig.fb.reject_next = None
    wrig.w.revert(partial.receipt_id, principal="ace")  # the partial is revertible like any receipt
    assert not any(s.get("uniqueid") == "hue-bridge-ui-mem-1" for s in wrig.fb.dump["sensors"].values())


def _partial_apply(fb: Any, apply_key: str, fail_key: str) -> Any:
    """A bridge that applies `apply_key` of a light PUT, then rejects `fail_key`: the real v1
    mixed success/error envelope."""
    def hook(m: str, p: str, b: Any) -> Any:
        if m != "PUT" or not p.startswith("/lights/") or not isinstance(b, dict) or fail_key not in b:
            return None
        lid = p.split("/")[2]
        fb.dump["lights"][lid]["state"][apply_key] = b[apply_key]
        return [{"success": {f"/lights/{lid}/state/{apply_key}": b[apply_key]}},
                {"error": {"type": 7, "address": f"/lights/{lid}/state/{fail_key}",
                           "description": f"invalid value, {b[fail_key]}, for parameter, {fail_key}"}}]
    return hook


def test_partially_applied_light_put_is_in_the_receipt_and_reverts(wrig: WRig) -> None:
    """Repro: `{on: true, bri: 999}`, the bridge applies `on` and rejects `bri`."""
    wrig.w.execute(Plan(B, "setup", (Op(OpKind.modify, Address(Class.lights, LIGHT, ("state",)),
                                        {"on": False}, expect_tag=None),)), principal="ace")
    pre = light_signature(wrig.fb.dump["lights"][LIGHT]["state"])
    assert pre["on"] is False
    wrig.fb.reject_next = _partial_apply(wrig.fb, "on", "bri")
    with pytest.raises(WriteFailed) as e:
        wrig.w.execute(Plan(B, "partial", (Op(OpKind.modify, Address(Class.lights, LIGHT, ("state",)),
                                              {"on": True, "bri": 999}, expect_tag=None),)), principal="ace")
    assert wrig.fb.dump["lights"][LIGHT]["state"]["on"] is True  # the bridge really applied `on`
    partial = wrig.w.store.get(e.value.receipt_id)
    assert partial is not None and len(partial.ops) == 1
    op = partial.ops[0]
    assert op.addr == Address(Class.lights, LIGHT, ("state",)) and op.outcome is OpOutcome.ok
    assert op.post_image is not None and op.post_image["state"]["on"] is True
    wrig.fb.reject_next = None
    wrig.w.revert(partial.receipt_id, principal="ace")
    assert light_signature(wrig.fb.dump["lights"][LIGHT]["state"]) == pre


def test_partially_applied_structural_put_is_in_the_receipt_and_reverts(wrig: WRig) -> None:
    """Same class on an ours scene: the bridge applies `name`, then rejects `lights`."""
    c = dc(wrig)
    sid = c.create_scene(B, "before", [LIGHT]).ops[0].addr.id
    name0 = wrig.fb.dump["scenes"][sid]["name"]
    fb = wrig.fb

    def hook(m: str, p: str, b: Any) -> Any:
        if m == "PUT" and p == f"/scenes/{sid}" and isinstance(b, dict) and "lights" in b:
            fb.dump["scenes"][sid]["name"] = b["name"]
            return [{"success": {f"/scenes/{sid}/name": b["name"]}},
                    {"error": {"type": 7, "address": f"/scenes/{sid}/lights", "description": "invalid value"}}]
        return None
    fb.reject_next = hook
    with pytest.raises(WriteFailed) as e:
        wrig.w.execute(Plan(B, "partial", (Op(OpKind.modify, Address(Class.scenes, sid),
                                              {"name": "after", "lights": [LIGHT]}, expect_tag=live_tag(fb, Class.scenes, sid)),)), principal="ace")
    assert fb.dump["scenes"][sid]["name"] != name0
    partial = wrig.w.store.get(e.value.receipt_id)
    assert partial is not None and [o.addr for o in partial.ops] == [Address(Class.scenes, sid)]
    fb.reject_next = None
    wrig.w.revert(partial.receipt_id, principal="ace")
    assert fb.dump["scenes"][sid]["name"] == name0


def test_fully_rejected_light_put_records_no_op(wrig: WRig) -> None:
    """A rejection that changed nothing leaves nothing to revert: no phantom op."""
    wrig.fb.reject_next = lambda m, p, b: ([{"error": {"type": 7, "address": p, "description": "invalid"}}]
                                           if m == "PUT" else None)
    with pytest.raises(WriteFailed) as e:
        dc(wrig).set_light(B, LIGHT, bri=100)
    partial = wrig.w.store.get(e.value.receipt_id)
    assert partial is not None and partial.ops == ()


def _ours_rule(wrig: WRig) -> str:
    r = wrig.w.execute(Plan(B, "mk", (Op(OpKind.create, Address(Class.sensors, "$ref:mem"), _sensor_body()),
                                      Op(OpKind.create, Address(Class.rules, "$ref:rule"), _rule_body("$ref:mem")))),
                       principal="ace")
    return r.ops[1].addr.id


def test_readback_compares_rule_actions(wrig: WRig) -> None:
    """The bridge acks an `actions` PUT but the readback holds other actions -> lost_race."""
    rid = _ours_rule(wrig)
    fb = wrig.fb
    new_actions = [{"address": f"/lights/{LIGHT}/state", "method": "PUT", "body": {"on": False}}]

    def race(m: str, p: str, b: Any) -> Any:
        if m == "PUT" and p == f"/rules/{rid}":
            fb.dump["rules"][rid]["actions"] = [{"address": f"/lights/{LIGHT}/state", "method": "PUT",
                                                 "body": {"on": True, "bri": 3}}]  # someone else won
            return [{"success": {f"/rules/{rid}/actions": b["actions"]}}]
        return None
    fb.reject_next = race
    with pytest.raises(WriteUnverified) as e:  # strict by default
        wrig.w.execute(Plan(B, "act", (Op(OpKind.modify, Address(Class.rules, rid), {"actions": new_actions}, expect_tag=live_tag(fb, Class.rules, rid)),)),
                       principal="ace")
    assert e.value.receipt.ops[0].outcome is OpOutcome.lost_race


def test_readback_compares_scene_lightstates(wrig: WRig) -> None:
    c = dc(wrig)
    sid = c.create_scene(B, "ls", [LIGHT]).ops[0].addr.id
    fb = wrig.fb

    def race(m: str, p: str, b: Any) -> Any:
        if m == "PUT" and p == f"/scenes/{sid}":
            fb.lightstates[sid] = {LIGHT: {"on": True, "bri": 9}}
            return [{"success": {f"/scenes/{sid}/lightstates": b["lightstates"]}}]
        return None
    fb.reject_next = race
    r = wrig.w.execute(Plan(B, "ls", (Op(OpKind.modify, Address(Class.scenes, sid),
                                         {"lightstates": {LIGHT: {"on": True, "bri": 200}}}, expect_tag=live_tag(fb, Class.scenes, sid)),)), principal="ace",
                       allow=frozenset({OpOutcome.lost_race}))
    assert r.ops[0].outcome is OpOutcome.lost_race
    fb.reject_next = None
    ok = wrig.w.execute(Plan(B, "ls2", (Op(OpKind.modify, Address(Class.scenes, sid),
                                           {"lightstates": {LIGHT: {"on": True, "bri": 200}}}, expect_tag=live_tag(fb, Class.scenes, sid)),)), principal="ace")
    assert ok.ops[0].outcome is OpOutcome.ok


def _ct_group(wrig: WRig) -> str:
    lights = wrig.fb.dump["lights"]
    return str(next(g for g, b in wrig.fb.dump["groups"].items() if len(b.get("lights", [])) >= 2
                    and all("ct" in lights[i]["state"] for i in b["lights"])))


def test_group_revert_refused_when_a_member_light_drifted(wrig: WRig) -> None:
    """Someone changes one member after our group write; revert must not overwrite it."""
    gid = _ct_group(wrig)
    r = dc(wrig).set_group(B, gid, on=True, bri=200, ct=300)
    member = wrig.fb.dump["groups"][gid]["lights"][1]
    wrig.fb.dump["lights"][member]["state"]["bri"] = 17  # a wall switch / another app
    with pytest.raises(WriteRefused) as e:
        dc(wrig).revert(B, r.receipt_id)
    assert e.value.code is Code.DIVERGED and f"/lights/{member}" in e.value.detail
    assert wrig.fb.dump["lights"][member]["state"]["bri"] == 17  # untouched


def test_light_revert_refused_when_the_light_drifted(wrig: WRig) -> None:
    r = dc(wrig).set_light(B, LIGHT, on=True, bri=77, xy=(0.3, 0.3), transitiontime=0)
    wrig.fb.dump["lights"][LIGHT]["state"]["xy"] = [0.5, 0.4]
    with pytest.raises(WriteRefused) as e:
        dc(wrig).revert(B, r.receipt_id)
    assert e.value.code is Code.DIVERGED and "state.xy" in e.value.detail


def test_group_revert_ignores_derived_member_fields(wrig: WRig) -> None:
    """Only light_signature fields count as drift; the bridge re-deriving hue/sat is not drift."""
    gid = _ct_group(wrig)
    r = dc(wrig).set_group(B, gid, on=True, bri=200, ct=300)
    for lid in wrig.fb.dump["groups"][gid]["lights"]:
        st = wrig.fb.dump["lights"][lid]["state"]
        if "hue" in st:
            st["hue"] = (int(st["hue"]) + 999) % 65535
    dc(wrig).revert(B, r.receipt_id)


def test_group_revert_after_recall_ignores_derived_ct_and_xy_quantisation(wrig: WRig) -> None:
    """Measured on a bridge: after a scene recall in xy mode the bridge re-derived ct
    (366 -> 443) and quantised xy ([0.5, 0.41] -> [0.4999, 0.4099]). Neither is a competing
    change; the member preflight must not refuse the revert on them."""
    gid = "82"
    c = dc(wrig)
    sid = c.create_scene(B, "q", [LIGHT], {LIGHT: {"on": True, "bri": 90, "xy": [0.5, 0.41]}}).ops[0].addr.id
    r = c.recall_scene(B, gid, sid)
    st = wrig.fb.dump["lights"][LIGHT]["state"]
    assert st["colormode"] == "xy"
    st["ct"], st["xy"] = 443, [0.4999, 0.4099]  # what the real bridge reported
    c.revert(B, r.receipt_id)


def test_drift_signature_drops_only_derived_ct_in_xy_mode() -> None:
    from hue_bridge_ui.writer.writer import drift_signature
    xy = {"on": True, "bri": 90, "colormode": "xy", "xy": [0.5, 0.41], "ct": 366, "hue": 1, "sat": 2}
    assert drift_signature(xy) == {"on": True, "bri": 90, "colormode": "xy", "xy": [0.5, 0.41]}
    ct = {"on": True, "bri": 90, "colormode": "ct", "xy": [0.5, 0.41], "ct": 366}
    assert drift_signature(ct) == {"on": True, "bri": 90, "colormode": "ct", "ct": 366}


def test_receipts_and_journal_carry_no_raw_key(wrig: WRig) -> None:
    c = dc(wrig)
    sid = c.create_scene(B, "k", [LIGHT]).ops[0].addr.id
    c.recall_scene(B, "82", sid)
    blob = (wrig.tmp / "journal" / "j.jsonl").read_bytes() + (wrig.tmp / "state.db").read_bytes()
    for wal in wrig.tmp.glob("state.db-wal"):
        blob += wal.read_bytes()
    assert wrig.ours.encode() not in blob and wrig.foreign.encode() not in blob
    assert b"key:web" in blob  # the tokenised owner IS there (the grep sees the real paths)
    stored = wrig.w.store.get(c.create_scene(B, "k2", [LIGHT]).receipt_id)
    assert stored is not None and stored.ops[0].post_image is not None
    assert "key:web" in json.dumps(stored.ops[0].post_image) and wrig.ours not in json.dumps(stored.ops[0].post_image)


def test_read_failure_is_never_read_as_gone(wrig: WRig) -> None:
    """A 429 is retried; any other read error raises; only error type 3 means the resource is gone."""
    from hue_bridge_ui.bridge.client import BridgeError
    from hue_bridge_ui.writer.writer import bridge_read

    calls: list[int] = []

    def flaky() -> str:
        calls.append(1)
        if len(calls) < 3:
            raise BridgeError("EC5EEDFFFEAF55DC: HTTP 429")
        return "ok"
    assert bridge_read(flaky, sleep=lambda s: None) == "ok" and len(calls) == 3
    with pytest.raises(BridgeError):
        bridge_read(lambda: (_ for _ in ()).throw(BridgeError("EC5EEDFFFEAF55DC: HTTP 503")), sleep=lambda s: None)
    assert wrig.w._read(Address(Class.scenes, "nosuchscene")) is None
    orig = wrig.w.reader.get_class
    wrig.w.reader.get_class = lambda c: (_ for _ in ()).throw(BridgeError("x: HTTP 500"))  # type: ignore[method-assign,assignment]
    try:
        with pytest.raises(BridgeError):
            wrig.w._read(Address(Class.lights, LIGHT))
    finally:
        wrig.w.reader.get_class = orig  # type: ignore[method-assign]


def test_e2e_exit_path_restores_a_run_that_aborted_before_revert_all(wrig: WRig) -> None:
    """The live e2e rig's finally (tests/e2e/conftest.py::restore_on_exit): a run that went red
    mid-way leaves receipts unreverted; the exit path reverts them and puts the test light back."""
    from tests.e2e.conftest import restore_on_exit
    before = wrig.structure()
    pre_light = dict(wrig.fb.dump["lights"][LIGHT]["state"])
    c = dc(wrig)
    c.set_light(B, LIGHT, on=True, bri=60, xy=(0.32, 0.33), transitiontime=0)
    c.set_group(B, "82", on=True, bri=140, ct=366, transitiontime=0)
    sid = c.create_scene(B, "aborted", [LIGHT], {LIGHT: {"on": True, "bri": 90, "xy": [0.5, 0.41]}}).ops[0].addr.id
    c.recall_scene(B, "82", sid)
    did = restore_on_exit(wrig.w, pre_light)
    assert sid not in wrig.fb.dump["scenes"] and len([d for d in did if d.startswith("reverted")]) == 4, did
    assert _no_volatile(_diff(before, wrig.structure())) == []
    assert restore_on_exit(wrig.w, pre_light) == []  # idempotent: a clean run does nothing
