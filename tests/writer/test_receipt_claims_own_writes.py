"""A receipt claims only what this op wrote,
and a revert undoes only that. One test per finding, each reproducing the finding's text."""

from __future__ import annotations

import os
import stat
from pathlib import Path
from typing import Any

import pytest

from hue_bridge_ui.bridge.client import BridgeError
from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, RecordKind
from hue_bridge_ui.writer.errors import Code, WriteFailed, WriteRefused
from hue_bridge_ui.writer.journal import Journal, pending_plans
from hue_bridge_ui.writer.writer import Op, Plan, light_signature
from tests.conftest import live_tag
from tests.writer.conftest import WRig

B = "EC5EEDFFFEAF55DC"
LIGHT = "8"
L8 = Address(Class.lights, LIGHT, ("state",))


def dc(r: WRig) -> DirectControl:
    return DirectControl({B: r.w}, principal="ace")


def _light(r: WRig) -> dict[str, Any]:
    return r.fb.dump["lights"][LIGHT]["state"]


def _on_at(r: WRig, bri: int) -> None:
    r.w.execute(Plan(B, "setup", (Op(OpKind.modify, L8, {"on": True, "bri": bri, "transitiontime": 0}, expect_tag=None),)),
                principal="ace")


# ---- a transport error after the intent ----------------------------------------

def _timeout_after(r: WRig, apply: bool, method: str = "PUT") -> None:
    orig = r.w._session.send

    def send(m: str, path: str, body: Any = None) -> Any:
        if m == method:
            r.w._session.send = orig  # once
            if apply:
                orig(m, path, body)  # the bridge applied it ...
            raise BridgeError(f"{B}: ReadTimeout on {m} {path}")  # ... and the response never came
        return orig(m, path, body)
    r.w._session.send = send  # type: ignore[method-assign]


def test_transport_error_after_bridge_applied_put_has_receipt_and_reverts(wrig: WRig) -> None:
    """Repro: set_light(bri=100) where the bridge applies the PUT and httpx raises ReadTimeout."""
    _on_at(wrig, 30)
    pre = light_signature(_light(wrig))
    alerts: list[tuple[str, str, str]] = []
    wrig.w._alert = lambda *a: alerts.append(a)
    _timeout_after(wrig, apply=True)
    with pytest.raises(WriteFailed) as e:
        dc(wrig).set_light(B, LIGHT, bri=100)
    assert _light(wrig)["bri"] == 100  # it landed
    r = wrig.w.store.get(e.value.receipt_id)
    assert r is not None and len(r.ops) == 1 and r.ops[0].outcome is OpOutcome.ok
    assert not pending_plans(wrig.w.journal)  # closed now, not at the next restart
    assert any(a[0] == "write_failed" for a in alerts)
    wrig.w.revert(r.receipt_id, principal="ace")
    assert light_signature(_light(wrig)) == pre


def test_transport_error_before_bridge_applied_is_unknown_and_revert_refuses(wrig: WRig) -> None:
    _on_at(wrig, 30)
    _timeout_after(wrig, apply=False)
    with pytest.raises(WriteFailed) as e:
        dc(wrig).set_light(B, LIGHT, bri=100)
    r = wrig.w.store.get(e.value.receipt_id)
    assert r is not None and [o.outcome for o in r.ops] == [OpOutcome.unknown]
    with pytest.raises(WriteRefused) as e2:
        wrig.w.revert(r.receipt_id, principal="ace")
    assert e2.value.reason == "receipt_outcome_unknown"
    assert _light(wrig)["bri"] == 30


def test_transport_error_on_a_later_op_keeps_the_earlier_ops_revertible(wrig: WRig) -> None:
    before = {k for k, v in wrig.fb.dump["sensors"].items() if str(v.get("uniqueid", "")).startswith("r4-")}
    mem = {"name": "r4", "type": "CLIPGenericStatus", "modelid": "HUE_BRIDGE_UI", "swversion": "1.0",
           "uniqueid": "r4-mem", "manufacturername": "hue_bridge_ui", "state": {"status": 0}}
    _on_at(wrig, 30)
    _timeout_after(wrig, apply=True)  # the PUT (op 1), after the POST landed
    with pytest.raises(WriteFailed) as e:
        wrig.w.execute(Plan(B, "two", (Op(OpKind.create, Address(Class.sensors, "$ref:m"), mem),
                                        Op(OpKind.modify, L8, {"bri": 100}, expect_tag=None))), principal="ace")
    r = wrig.w.store.get(e.value.receipt_id)
    assert r is not None and [(o.kind, o.outcome) for o in r.ops] == [(OpKind.create, OpOutcome.ok),
                                                                     (OpKind.modify, OpOutcome.ok)]
    wrig.w.revert(r.receipt_id, principal="ace")
    assert {k for k, v in wrig.fb.dump["sensors"].items() if str(v.get("uniqueid", "")).startswith("r4-")} == before
    assert _light(wrig)["bri"] == 30


# ---- light/group writes are verified on readback ---------------------------------

def test_competing_bri_before_readback_is_lost_race_and_revert_keeps_it(wrig: WRig) -> None:
    """Repro: light 8 on at bri 100; write bri 50; another client sets bri 200 before readback;
    the revert must not put 100 back over that client's 200."""
    _on_at(wrig, 100)
    fb = wrig.fb

    def other_client(lid: str, body: Any) -> None:
        if lid == LIGHT and body.get("bri") == 50:
            fb.dump["lights"][LIGHT]["state"]["bri"] = 200
    fb.put_hook = other_client
    r = dc(wrig).set_light(B, LIGHT, bri=50, transitiontime=0)
    fb.put_hook = None
    assert r.ops[0].outcome is OpOutcome.lost_race
    with pytest.raises(WriteRefused):
        wrig.w.revert(r.receipt_id, principal="ace")
    assert _light(wrig)["bri"] == 200


def test_competing_member_change_on_group_write_is_lost_race(wrig: WRig) -> None:
    _on_at(wrig, 100)
    fb = wrig.fb

    def other_client(lid: str, body: Any) -> None:
        if lid == LIGHT and body.get("bri") == 50:
            fb.dump["lights"][LIGHT]["state"]["bri"] = 200
    fb.put_hook = other_client
    r = dc(wrig).set_group(B, "82", bri=50)
    fb.put_hook = None
    assert r.ops[0].outcome is OpOutcome.lost_race


def test_light_readback_tolerates_xy_quantisation_and_ct_clamp(wrig: WRig) -> None:
    _on_at(wrig, 100)
    st = _light(wrig)
    cap = wrig.fb.dump["lights"][LIGHT].setdefault("capabilities", {}).setdefault("control", {})
    cap["ct"] = {"min": 153, "max": 454}
    fb = wrig.fb

    def bridge_rounds(lid: str, body: Any) -> None:
        if "xy" in body:
            st["xy"] = [round(body["xy"][0] - 0.0001, 4), round(body["xy"][1] - 0.0001, 4)]
        if "ct" in body:
            st["ct"] = min(body["ct"], 454)
    fb.put_hook = bridge_rounds
    a = dc(wrig).set_light(B, LIGHT, xy=(0.5, 0.41))
    b = dc(wrig).set_light(B, LIGHT, ct=500)
    fb.put_hook = None
    assert [a.ops[0].outcome, b.ops[0].outcome] == [OpOutcome.ok, OpOutcome.ok]


# ---- the inverse restores only what the op wrote --------------------------------

def _ours_rule(r: WRig) -> str:
    mem = {"name": "m", "type": "CLIPGenericStatus", "modelid": "HUE_BRIDGE_UI", "swversion": "1.0",
           "uniqueid": "r4-rule-mem", "manufacturername": "hue_bridge_ui", "state": {"status": 0}}
    rule = {"name": "A", "status": "enabled",
            "conditions": [{"address": "/sensors/$ref:m/state/status", "operator": "eq", "value": "1"}],
            "actions": [{"address": f"/lights/{LIGHT}/state", "method": "PUT", "body": {"on": True}}]}
    out = r.w.execute(Plan(B, "mk", (Op(OpKind.create, Address(Class.sensors, "$ref:m"), mem),
                                     Op(OpKind.create, Address(Class.rules, "$ref:r"), rule))), principal="ace")
    return out.ops[1].addr.id


def test_rename_revert_does_not_undo_a_concurrent_disable(wrig: WRig) -> None:
    """Repro: rename owned rule A -> B; another client disables it between pre-image and readback;
    reverting the rename restores the name only."""
    rid = _ours_rule(wrig)
    fb = wrig.fb
    name_a = fb.dump["rules"][rid]["name"]

    def other_client(m: str, p: str, b: Any) -> Any:
        if m == "PUT" and p == f"/rules/{rid}":
            fb.reject_next = None
            fb.dump["rules"][rid]["status"] = "disabled"  # someone else, in our window
            fb.dump["rules"][rid]["name"] = b["name"]
            return [{"success": {f"/rules/{rid}/name": b["name"]}}]
        return None
    fb.reject_next = other_client
    r = wrig.w.execute(Plan(B, "rename", (Op(OpKind.modify, Address(Class.rules, rid), {"name": "B"}, expect_tag=live_tag(fb, Class.rules, rid)),)),
                       principal="ace")
    assert r.ops[0].outcome is OpOutcome.ok and r.ops[0].written == frozenset({"name"})
    wrig.w.revert(r.receipt_id, principal="ace")
    assert fb.dump["rules"][rid]["name"] == name_a
    assert fb.dump["rules"][rid]["status"] == "disabled"  # theirs, kept


def test_scene_lightstate_revert_restores_only_the_written_light(wrig: WRig) -> None:
    other = next(lid for lid in wrig.fb.dump["lights"] if lid != LIGHT)
    c = dc(wrig)
    sid = c.create_scene(B, "two", [LIGHT, other], {LIGHT: {"on": True, "bri": 10}, other: {"on": True, "bri": 20}}
                         ).ops[0].addr.id
    fb = wrig.fb

    def other_client(m: str, p: str, b: Any) -> Any:
        if m == "PUT" and p == f"/scenes/{sid}":
            fb.reject_next = None
            fb.lightstates[sid][other] = {"on": True, "bri": 99}  # someone else edits the other light
            fb.lightstates[sid].update(b["lightstates"])
            return [{"success": {f"/scenes/{sid}/lightstates/{LIGHT}/bri": 50}}]
        return None
    fb.reject_next = other_client
    r = c.edit_scene(B, sid, lightstates={LIGHT: {"on": True, "bri": 50}})
    assert r.ops[0].written == frozenset({f"lightstates.{LIGHT}"})
    c.revert(B, r.receipt_id)
    assert fb.lightstates[sid][LIGHT] == {"on": True, "bri": 10}
    assert fb.lightstates[sid][other] == {"on": True, "bri": 99}


def test_light_revert_restores_only_written_fields(wrig: WRig) -> None:
    _on_at(wrig, 100)
    st = _light(wrig)
    xy0 = list(st["xy"])
    r = dc(wrig).set_light(B, LIGHT, bri=50)
    assert r.ops[0].written == frozenset({"state.bri"})
    st["xy"] = [0.2, 0.2]  # someone else changes the colour after our bri write
    dc(wrig).revert(B, r.receipt_id)
    assert st["bri"] == 100 and st["xy"] == [0.2, 0.2] and xy0 != [0.2, 0.2]


# ---- self-mutated exemption is per field, not per light --------------------------

def _drive_bri_rule(r: WRig) -> str:
    mem = {"name": "m", "type": "CLIPGenericStatus", "modelid": "HUE_BRIDGE_UI", "swversion": "1.0",
           "uniqueid": "r4-drive", "manufacturername": "hue_bridge_ui", "state": {"status": 0}}
    rule = {"name": "drive", "status": "enabled",
            "conditions": [{"address": "/sensors/$ref:m/state/status", "operator": "eq", "value": "1"}],
            "actions": [{"address": f"/lights/{LIGHT}/state", "method": "PUT", "body": {"bri": 10}}]}
    out = r.w.execute(Plan(B, "drive", (Op(OpKind.modify, L8, {"on": True, "bri": 77, "xy": [0.3, 0.3]}, expect_tag=None),
                                        Op(OpKind.create, Address(Class.sensors, "$ref:m"), mem),
                                        Op(OpKind.create, Address(Class.rules, "$ref:r"), rule))), principal="ace")
    return out.receipt_id


def test_external_colour_change_on_a_rule_driven_light_refuses_revert(wrig: WRig) -> None:
    """Repro: a receipt modifies light 8 and creates a rule writing only its bri; the light's colour
    changes externally; revert must refuse instead of overwriting it."""
    rid = _drive_bri_rule(wrig)
    _light(wrig)["xy"] = [0.6, 0.35]
    with pytest.raises(WriteRefused) as e:
        wrig.w.revert(rid, principal="ace")
    assert e.value.code is Code.DIVERGED and "state.xy" in e.value.detail
    assert _light(wrig)["xy"] == [0.6, 0.35]


def test_the_rule_driven_field_itself_is_still_exempt(wrig: WRig) -> None:
    rid = _drive_bri_rule(wrig)
    _light(wrig)["bri"] = 10  # our own rule fired
    wrig.w.revert(rid, principal="ace")


# ---- a missing resource on recovery readback is `unknown` ------------------------

def test_recovered_group_intent_with_group_gone_is_unknown(wrig: WRig) -> None:
    """Repro: crash after journaling a group 82 action intent (member 8 at bri 100); group 82 is
    deleted and light 8 set to bri 200; the recovered receipt must not revert 8 to 100."""
    _on_at(wrig, 100)
    w = wrig.w
    gaddr = Address(Class.groups, "82", ("action",))
    pre = w._pre_image(gaddr.resource)
    assert pre is not None and LIGHT in pre["_members"]
    w._log(RecordKind.intent, {"receipt_id": "rc_r4crash", "op": 0, "kind": "modify", "method": "PUT",
                               "path": "/groups/82/action", "body": {"bri": 150}, "pre_image": pre, "tag": None,
                               "plan": {"automation_id": "crash", "principal": "ace", "source_snapshot": {}}})
    w.close()  # the process died here
    del wrig.fb.dump["groups"]["82"]
    _light(wrig)["bri"] = 200
    wrig.w = wrig.writer()
    (r,) = wrig.w.recovered
    assert [o.outcome for o in r.ops] == [OpOutcome.unknown]
    with pytest.raises(WriteRefused) as e:
        wrig.w.revert(r.receipt_id, principal="ace")
    assert e.value.reason == "receipt_outcome_unknown"
    assert _light(wrig)["bri"] == 200


# ---- the journal's directory entry is durable before the first append returns -----

def test_first_append_fsyncs_the_journal_directory_and_new_parents(tmp_path: Path,
                                                                    monkeypatch: pytest.MonkeyPatch) -> None:
    synced: list[int] = []
    real = os.fsync

    def rec(fd: int) -> None:
        st = os.fstat(fd)
        if stat.S_ISDIR(st.st_mode):
            synced.append(st.st_ino)
        real(fd)
    monkeypatch.setattr(os, "fsync", rec)
    jp = tmp_path / "a" / "b" / "j.jsonl"
    j = Journal(jp)
    j.append(RecordKind.intent, {"receipt_id": "x", "op": 0})
    for d in (tmp_path, tmp_path / "a", tmp_path / "a" / "b"):
        assert d.stat().st_ino in synced, d
    synced.clear()
    j.append(RecordKind.intent, {"receipt_id": "x", "op": 1})
    assert synced == []  # only the first append creates the name


# ---- the live tier without --proxy restores on exit too ---------------------------

def test_live_rig_without_proxy_restores_the_test_light_on_exit(wrig: WRig, tmp_path: Path) -> None:
    """Repro: live, no --proxy, light 8 initially off is turned on, the test raises before its own
    cleanup -> fixture teardown must put the light back."""
    from hue_bridge_ui.writer.allowlist import Allowlist
    from tests._fixtures import DEV_BRIDGE
    from tests.e2e import conftest as e2e
    wrig.w.close()
    st = _light(wrig)
    st["on"] = False
    pre = light_signature(st)
    canary = tmp_path / "c.key"
    canary.write_text(wrig.keyfile.read_text())
    gen = e2e._rig("live", DEV_BRIDGE, "127.0.0.1", wrig.port, wrig.pki.ca, wrig.keyfile, canary, b"", False,
                   tmp_path / "rig", Allowlist(frozenset({DEV_BRIDGE}), frozenset({DEV_BRIDGE})), wrig.fb)
    (tmp_path / "rig").mkdir()
    p2 = next(gen)
    DirectControl({B: p2.w}, principal="ace").set_light(B, LIGHT, on=True, bri=80)
    assert _light(wrig)["on"] is True
    gen.close()  # the test raised; teardown runs
    assert light_signature(_light(wrig)) == pre
    wrig.w = wrig.writer(store="after")


# ---- a group action may recall a scene created earlier in the same plan ----------

def test_recall_of_a_scene_created_earlier_in_the_plan_is_accepted(wrig: WRig) -> None:
    ops = (Op(OpKind.create, Address(Class.scenes, "$ref:s"),
              {"name": "pending", "lights": [LIGHT], "type": "LightScene",
               "lightstates": {LIGHT: {"on": True, "bri": 33}}}),
           Op(OpKind.modify, Address(Class.groups, "82", ("action",)), {"scene": "$ref:s"}, expect_tag=None))
    r = wrig.w.execute(Plan(B, "pending", ops), principal="ace")
    sid = r.ops[0].addr.id
    assert wrig.fb.writes[-1][1] == "/groups/82/action" and wrig.fb.writes[-1][2] == {"scene": sid}
    assert _light(wrig)["bri"] == 33


def test_recall_of_a_ref_of_another_class_is_refused(wrig: WRig) -> None:
    mem = {"name": "m", "type": "CLIPGenericStatus", "modelid": "HUE_BRIDGE_UI", "swversion": "1.0",
           "uniqueid": "r4-notascene", "manufacturername": "hue_bridge_ui", "state": {"status": 0}}
    ops = (Op(OpKind.create, Address(Class.sensors, "$ref:s"), mem),
           Op(OpKind.modify, Address(Class.groups, "82", ("action",)), {"scene": "$ref:s"}, expect_tag=None))
    n = len(wrig.fb.writes)
    with pytest.raises(WriteRefused) as e:
        wrig.w.execute(Plan(B, "wrongclass", ops), principal="ace")
    assert e.value.code is Code.OWNERSHIP and len(wrig.fb.writes) == n
