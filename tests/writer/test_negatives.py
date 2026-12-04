"""Ownership negatives: every refusal asserts reason code OWNERSHIP and that nothing was sent."""

from __future__ import annotations

import json
import secrets
from typing import Any

import pytest

from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpKind
from hue_bridge_ui.writer.allowlist import Allowlist
from tests._fixtures import DEV_BRIDGE
from hue_bridge_ui.writer.errors import Code, WriteRefused
from hue_bridge_ui.writer.writer import Op, Plan
from tests.conftest import live_tag
from tests.writer.conftest import WRig, foreign_owner_raw

B = DEV_BRIDGE
LIGHT = "8"


def _refused(fn: Any, rig: WRig, *, code: Code = Code.OWNERSHIP) -> WriteRefused:
    before = json.dumps(rig.structure(), sort_keys=True)
    n = len(rig.fb.writes)
    with pytest.raises(WriteRefused) as e:
        fn()
    assert e.value.code is code, e.value
    assert len(rig.fb.writes) == n, rig.fb.writes[n:]  # nothing reached the bridge
    assert json.dumps(rig.structure(), sort_keys=True) == before  # bridge unchanged
    return e.value


def _iconnecthue_scene(rig: WRig) -> str:
    owner = foreign_owner_raw(rig.fb)
    return str(next(s for s, b in rig.fb.dump["scenes"].items() if b.get("owner") == owner))


def test_structural_write_to_foreign_light_refused(wrig: WRig) -> None:
    """A light's `name` is a device_config write; any other light key is still refused,
    now as an off-table device_config key (SHAPE), with nothing sent."""
    e = _refused(lambda: wrig.w.execute(Plan(B, "x", (Op(OpKind.modify, Address(Class.lights, LIGHT),
                                                         {"name": "pwned", "modelid": "x"}, expect_tag=None),)),
                                        principal="ace"), wrig, code=Code.SHAPE)
    assert e.reason == "device_config_key"


def test_structural_write_to_group_membership_refused(wrig: WRig) -> None:
    e = _refused(lambda: wrig.w.execute(Plan(B, "x", (Op(OpKind.modify, Address(Class.groups, "82"),
                                                         {"lights": ["8", "9"]}, expect_tag=None),)), principal="ace"), wrig)
    assert e.reason == "shared_unowned_structural"


def test_put_to_iconnecthue_scene_refused(wrig: WRig) -> None:
    sid = _iconnecthue_scene(wrig)
    e = _refused(lambda: DirectControl({B: wrig.w}, principal="ace").edit_scene(B, sid, name="mine now"), wrig)
    assert e.reason == "foreign_structural"


def test_delete_of_iconnecthue_scene_refused_even_with_confirmation(wrig: WRig) -> None:
    sid = _iconnecthue_scene(wrig)
    e = _refused(lambda: DirectControl({B: wrig.w}, principal="ace").delete_scene(
        B, sid, confirm=f"delete /scenes/{sid}"), wrig)
    assert e.reason == "foreign_delete"


def test_delete_of_ours_sensor_referenced_by_foreign_rule_refused(wrig: WRig) -> None:
    body = {"name": "mem", "type": "CLIPGenericStatus", "modelid": "HUE_BRIDGE_UI", "swversion": "1",
            "uniqueid": "hue-bridge-ui-mem-x", "manufacturername": "hue_bridge_ui", "state": {"status": 0}}
    r = wrig.w.execute(Plan(B, "mem", (Op(OpKind.create, Address(Class.sensors, "$ref:m"), body),)), principal="ace")
    sid = r.ops[0].addr.id
    # a foreign app (iConnectHue's key) builds a rule on our sensor
    wrig.fb.dump["rules"]["9999"] = {
        "name": "foreign on ours", "owner": foreign_owner_raw(wrig.fb), "status": "enabled", "recycle": False,
        "conditions": [{"address": f"/sensors/{sid}/state/status", "operator": "eq", "value": "1"}],
        "actions": [{"address": "/groups/0/action", "method": "PUT", "body": {"on": False}}]}
    e = _refused(lambda: wrig.w.execute(Plan(B, "del", (Op(OpKind.delete, Address(Class.sensors, sid), expect_tag=live_tag(wrig.fb, Class.sensors, sid)),)),
                                        principal="ace", confirm=f"delete /sensors/{sid}"), wrig)
    assert e.reason == "reverse_ref" and "rules/9999" in e.detail
    # and revert-of-create is the same delete: also refused
    _refused(lambda: wrig.w.revert(r.receipt_id, principal="ace"), wrig)
    del wrig.fb.dump["rules"]["9999"]
    wrig.w.revert(r.receipt_id, principal="ace")
    assert sid not in wrig.fb.dump["sensors"]


def test_rule_targeting_foreign_sensor_state_refused(wrig: WRig) -> None:
    foreign_clip = next(s for s, b in wrig.fb.dump["sensors"].items() if b["type"] == "CLIPGenericStatus")
    body = {"name": "r", "conditions": [{"address": "/sensors/1/state/daylight", "operator": "eq", "value": "true"}],
            "actions": [{"address": f"/sensors/{foreign_clip}/state", "method": "PUT", "body": {"status": 1}}]}
    e = _refused(lambda: wrig.w.execute(Plan(B, "r", (Op(OpKind.create, Address(Class.rules, "$ref:r"), body),)),
                                        principal="ace"), wrig)
    assert e.reason == "target_ownership"


def test_rule_recalling_foreign_scene_refused(wrig: WRig) -> None:
    sid = _iconnecthue_scene(wrig)
    body = {"name": "r", "conditions": [{"address": "/sensors/1/state/daylight", "operator": "eq", "value": "true"}],
            "actions": [{"address": "/groups/82/action", "method": "PUT", "body": {"scene": sid}}]}
    e = _refused(lambda: wrig.w.execute(Plan(B, "r", (Op(OpKind.create, Address(Class.rules, "$ref:r"), body),)),
                                        principal="ace"), wrig)
    assert e.reason == "body_scene_ownership"


def test_recall_of_foreign_scene_is_a_permitted_state_write(wrig: WRig) -> None:
    sid = _iconnecthue_scene(wrig)
    grp = next(g for g, b in wrig.fb.dump["groups"].items() if set(wrig.fb.dump["scenes"][sid]["lights"])
               <= set(b.get("lights", [])))
    r = DirectControl({B: wrig.w}, principal="ace").recall_scene(B, grp, sid)
    assert r.ops[0].addr == Address(Class.groups, grp, ("action",))


def test_write_to_non_writable_bridge_refused(wrig: WRig) -> None:
    w = wrig.writer(Allowlist(frozenset({"EC5EEDFFFE1475F8"}), frozenset({B})), store="other")
    try:
        e = _refused(lambda: DirectControl({B: w}, principal="ace").set_light(B, LIGHT, on=True), wrig)
        assert e.reason == "bridge_not_writable"
    finally:
        w.close()
    e2 = _refused(lambda: DirectControl({B: wrig.w}, principal="ace").set_light("EC5EEDFFFE1475F8", "1", on=True),
                  wrig)
    assert e2.reason == "bridge_not_writable"


@pytest.mark.parametrize("env", [{}, {"HUE_BRIDGE_UI_WRITABLE_BRIDGES": ""}, {"HUE_BRIDGE_UI_WRITABLE_BRIDGES": " , "}])
def test_empty_allowlist_refuses_every_write(wrig: WRig, env: dict[str, str]) -> None:
    w = wrig.writer(Allowlist.from_env(env), store="empty")
    try:
        dc = DirectControl({B: w}, principal="ace")
        for fn in (lambda: dc.set_light(B, LIGHT, on=True), lambda: dc.set_group(B, "82", bri=10),
                   lambda: dc.create_scene(B, "s", [LIGHT]), lambda: dc.recall_scene(B, "82", "x"),
                   lambda: w.revert("rc_x", principal="ace")):
            e = _refused(fn, wrig)
            assert e.reason == "allowlist_empty"
    finally:
        w.close()


def test_allowlist_rejects_non_bridge_ids() -> None:
    with pytest.raises(ValueError):
        Allowlist.from_env({"HUE_BRIDGE_UI_WRITABLE_BRIDGES": "192.0.2.201"})


def test_unknown_principal_refused(wrig: WRig) -> None:
    e = _refused(lambda: DirectControl({B: wrig.w}, principal="mallory").set_light(B, LIGHT, on=True), wrig)
    assert e.reason == "unknown_principal"


def test_state_write_body_off_allowlist_refused(wrig: WRig) -> None:
    _refused(lambda: wrig.w.execute(Plan(B, "x", (Op(OpKind.modify, Address(Class.lights, LIGHT, ("state",)),
                                                     {"effect": "colorloop"}, expect_tag=None),)), principal="ace"), wrig,
             code=Code.SHAPE)


def test_capacity_boundaries(wrig: WRig) -> None:
    dc = DirectControl({B: wrig.w}, principal="ace")
    used = len(wrig.fb.dump["scenes"])
    for slack, ok in ((-1, False), (0, True), (1, True)):
        # available = delta(1) + reserve(5) + slack
        wrig.fb.dump["_capabilities"]["scenes"]["total"] = used + 1 + 5 + slack
        if ok:
            r = dc.create_scene(B, f"cap{slack}", [LIGHT])
            dc.revert(B, r.receipt_id)
        else:
            e = _refused(lambda: dc.create_scene(B, "cap", [LIGHT]), wrig, code=Code.CAPACITY)
            assert e.reason == "under_reserve"


def test_mutating_session_constructible_only_inside_writer(wrig: WRig) -> None:
    from hue_bridge_ui.writer.session import MutatingSession

    with pytest.raises(TypeError, match="only be constructed inside hue_bridge_ui.writer"):
        MutatingSession(wrig.w.reader, wrig.keyfile, ca_path=wrig.pki.ca, port=wrig.port)


def test_tokenisation_off_puts_the_raw_key_in_the_journal(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """Mutation check: with tokenisation AND the persistence guard disabled the grep MUST find the
    key (it sees the real path). With only tokenisation off, the guard refuses and nothing leaks."""
    import hue_bridge_ui.writer.journal as jmod
    wrig.w.reader.tokenise = lambda obj: obj  # type: ignore[method-assign]
    with pytest.raises(jmod.PersistRefused):
        DirectControl({B: wrig.w}, principal="ace").create_scene(B, "k" + secrets.token_hex(2), [LIGHT])
    j = wrig.tmp / "journal" / "j.jsonl"
    assert not j.exists() or wrig.ours.encode() not in j.read_bytes()
    monkeypatch.setattr(jmod, "_guard", lambda text, forbid=frozenset(): None)
    DirectControl({B: wrig.w}, principal="ace").create_scene(B, "k" + secrets.token_hex(2), [LIGHT])
    assert wrig.ours.encode() in j.read_bytes()


# ---- $ref symbols ----------------------------------

_MEM = {"name": "m", "type": "CLIPGenericStatus", "modelid": "HUE_BRIDGE_UI", "swversion": "1.0",
        "uniqueid": "hue-bridge-ui-mem-r3", "manufacturername": "hue_bridge_ui", "state": {"status": 0}}
_DAYLIGHT = [{"address": "/sensors/1/state/daylight", "operator": "eq", "value": "true"}]
_OK_RULE = {"name": "r", "status": "disabled", "conditions": _DAYLIGHT,
            "actions": [{"address": f"/lights/{LIGHT}/state", "method": "PUT", "body": {"on": True}}]}


def test_ref_symbol_reused_in_another_class_refused(wrig: WRig) -> None:
    """Repro: a valid CLIP sensor create at `sensors/$ref:m`, then `rules/$ref:m`
    `{"status": "disabled"}`, where the next sensor id equals a present foreign rule's id."""
    new_sensor_id = str(max(int(k) for k in wrig.fb.dump["sensors"] if k.isdigit()) + 1)
    assert new_sensor_id in wrig.fb.dump["rules"]  # the collision the finding describes is real here
    assert wrig.fb.dump["rules"][new_sensor_id]["owner"] != wrig.ours
    ops = (Op(OpKind.create, Address(Class.sensors, "$ref:m"), _MEM),
           Op(OpKind.modify, Address(Class.rules, "$ref:m"), {"status": "disabled"}, expect_tag=None))
    e = _refused(lambda: wrig.w.execute(Plan(B, "x", ops), principal="ace"), wrig)
    assert e.reason == "ref_class_mismatch"


def test_ref_with_no_preceding_create_refused(wrig: WRig) -> None:
    ops = (Op(OpKind.modify, Address(Class.rules, "$ref:r"), {"status": "disabled"}, expect_tag=None),
           Op(OpKind.create, Address(Class.rules, "$ref:r"), _OK_RULE))
    e = _refused(lambda: wrig.w.execute(Plan(B, "x", ops), principal="ace"), wrig)
    assert e.reason == "ref_undefined"


def test_ref_embedded_in_body_must_match_class(wrig: WRig) -> None:
    """A rule condition naming `/sensors/$ref:s` where `$ref:s` was created as a scene."""
    ops = (Op(OpKind.create, Address(Class.scenes, "$ref:s"), {"name": "s", "lights": [LIGHT], "type": "LightScene"}),
           Op(OpKind.create, Address(Class.rules, "$ref:r"),
              {**_OK_RULE, "conditions": [{"address": "/sensors/$ref:s/state/status", "operator": "eq",
                                           "value": "1"}]}))
    e = _refused(lambda: wrig.w.execute(Plan(B, "x", ops), principal="ace"), wrig)
    assert e.reason == "ref_class_mismatch"


def test_ref_modify_cannot_install_a_foreign_action(wrig: WRig) -> None:
    """Repro: create a valid disabled rule at `$ref:r`, then modify `$ref:r` with an
    action PUTting `{"status": 1}` to a foreign CLIP sensor's `/state`."""
    foreign_clip = next(s for s, b in wrig.fb.dump["sensors"].items() if b["type"] == "CLIPGenericStatus")
    bad = {"actions": [{"address": f"/sensors/{foreign_clip}/state", "method": "PUT", "body": {"status": 1}}]}
    ops = (Op(OpKind.create, Address(Class.rules, "$ref:r"), _OK_RULE),
           Op(OpKind.modify, Address(Class.rules, "$ref:r"), bad, expect_tag=None))
    e = _refused(lambda: wrig.w.execute(Plan(B, "x", ops), principal="ace"), wrig)
    assert e.reason == "target_ownership"


def test_ref_modify_cannot_install_an_unsafe_compiled_shape(wrig: WRig) -> None:
    """The merged `$ref` body runs check_compiled too: a body key outside the compiled allowlist."""
    bad = {"actions": [{"address": f"/lights/{LIGHT}/state", "method": "PUT", "body": {"effect": "colorloop"}}]}
    ops = (Op(OpKind.create, Address(Class.rules, "$ref:r"), _OK_RULE),
           Op(OpKind.modify, Address(Class.rules, "$ref:r"), bad, expect_tag=None))
    e = _refused(lambda: wrig.w.execute(Plan(B, "x", ops), principal="ace"), wrig, code=Code.SHAPE)
    assert e.reason == "compiled_body"


def test_valid_ref_modify_in_plan_still_works(wrig: WRig) -> None:
    ops = (Op(OpKind.create, Address(Class.rules, "$ref:r"), _OK_RULE),
           Op(OpKind.modify, Address(Class.rules, "$ref:r"), {"status": "enabled"}, expect_tag=None))
    r = wrig.w.execute(Plan(B, "x", ops), principal="ace")
    assert wrig.fb.dump["rules"][r.ops[0].addr.id]["status"] == "enabled"
    wrig.w.revert(r.receipt_id, principal="ace")
