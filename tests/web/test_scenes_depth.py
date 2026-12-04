"""Scenes depth.

Delete ours (typed name; the writer's referrer refusals named), try-it / discard as ONE receipt,
Duplicate as mine for a foreign scene (foreign untouched), the same-name cue and the
capacity guard. Every write goes through the production wiring over the writable fake bridge.
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hue_bridge_ui.config import load
from hue_bridge_ui.control import DirectControl, TryFailed
from hue_bridge_ui.core.address import Address, Class
from hue_bridge_ui.core.receipts import OpKind, OpOutcome
from hue_bridge_ui.runtime import Runtime, build_app
from hue_bridge_ui.writer.errors import Code, WriteRefused
from hue_bridge_ui.writer.writer import Op, Plan
from tests.writer.conftest import WRig
from tests.writer.conftest import wrig as wrig  # noqa: F401 - the writable fake bridge fixture, used by name
from tests._fixtures import HOUSE_ENV

B = "EC5EEDFFFEAF55DC"
LIGHT = "8"
GROUP = "82"


@pytest.fixture
def app(wrig: WRig, tmp_path: Path) -> Iterator[tuple[TestClient, Runtime]]:
    secret = secrets.token_urlsafe(32)
    (tmp_path / "secret").write_text(secret)
    env = {"HUE_BRIDGE_UI_BRIDGES": f"{B}@127.0.0.1:{wrig.port}", f"HUE_BRIDGE_UI_KEYFILE_{B}": str(wrig.keyfile),
           "HUE_BRIDGE_UI_CA": str(wrig.pki.ca), "HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"),
           "HUE_BRIDGE_UI_DB": str(tmp_path / "d.db"), "HUE_BRIDGE_UI_SSE": "0", "HUE_BRIDGE_UI_WRITABLE_BRIDGES": B,
           "HUE_BRIDGE_UI_JOURNAL_DIR": str(tmp_path / "j"), "HUE_BRIDGE_UI_ALLOWED_HOSTS": "ui.example"}
    rt = Runtime(load({**HOUSE_ENV, **env}))
    rt.start_live(threads=False)
    wrig.w.close()  # the app opens its own writer on the same fake
    rt.open_writers()
    app = build_app(rt)
    c = TestClient(app, base_url="https://ui.example",
                   headers={"x-hue-bridge-ui-secret": secret, "x-hue-bridge-ui-principal": "ace", "origin": "https://ui.example"})
    try:
        c.headers["x-hue-bridge-ui-csrf"] = c.get("/api/csrf").json()["csrf"]
        yield c, rt
    finally:
        c.close()
        rt.close()  # its writers, clients, pin store and cache
        wrig.w = wrig.writer(store="after")


def _create(c: TestClient, name: str = "c4 scene") -> tuple[str, str]:
    url = f"/api/write/scene/{B}"
    r = c.post(url, json={"name": name, "lights": [LIGHT],
                                              "lightstates": {LIGHT: {"on": True, "bri": 120, "ct": 300}}})
    assert r.status_code == 200, r.text
    rec = r.json()["receipt"]
    return rec["ops"][0]["addr"].split("/")[2], rec["receipt_id"]


def _foreign_scene(wrig: WRig) -> str:
    return str(next(i for i, s in wrig.fb.dump["scenes"].items() if s.get("group") == GROUP and s.get("owner") != wrig.ours))


def _scene_bytes(wrig: WRig, sid: str) -> str:
    return str(json.dumps([wrig.fb.dump["scenes"][sid], wrig.fb.lightstates.get(sid)], sort_keys=True))


# ---------------------------------------------------------------- delete (ours only, typed name)

def test_delete_wrong_confirm_is_400_and_nothing_sent(app: tuple[TestClient, Runtime], wrig: WRig) -> None:
    c, _ = app
    sid, _ = _create(c)
    n = len(wrig.fb.writes)
    url = f"/api/write/scene/{B}/{sid}/delete"
    r = c.post(url, json={"confirm": "not its name"})
    assert r.status_code == 400 and r.json()["code"] == "CONFIRM", r.text
    assert len(wrig.fb.writes) == n and sid in wrig.fb.dump["scenes"]


def test_delete_ours_with_its_name_deletes_and_is_not_revertible(app: tuple[TestClient, Runtime],
                                                                 wrig: WRig) -> None:
    c, _ = app
    sid, _ = _create(c, "c4 gone")
    url = f"/api/write/scene/{B}/{sid}/delete"
    r = c.post(url, json={"confirm": "c4 gone"})
    assert r.status_code == 200, r.text
    assert sid not in wrig.fb.dump["scenes"]
    url = f"/api/write/revert/{B}/{r.json()['receipt']['receipt_id']}"
    rv = c.post(url)
    assert rv.status_code == 400 and rv.json()["code"] == "NOT_REVERTIBLE", rv.text


def test_delete_with_foreign_referrer_is_403_reverse_ref_naming_it(app: tuple[TestClient, Runtime],
                                                                   wrig: WRig) -> None:
    c, _ = app
    sid, _ = _create(c, "c4 ref f")
    wrig.fb.dump["rules"]["991"] = {
        "name": "foreign recall", "owner": wrig.foreign, "status": "enabled",
        "conditions": [{"address": "/sensors/1/state/lastupdated", "operator": "dx"}],
        "actions": [{"address": f"/groups/{GROUP}/action", "method": "PUT", "body": {"scene": sid}}]}
    url = f"/api/write/scene/{B}/{sid}/delete"
    r = c.post(url, json={"confirm": "c4 ref f"})
    assert r.status_code == 403, r.text
    j = r.json()
    assert j["code"] == "OWNERSHIP" and j["reason"] == "reverse_ref" and "rules/991" in j["detail"], j
    assert sid in wrig.fb.dump["scenes"]


def test_delete_with_ours_referrer_outside_plan_is_409_dependency_naming_it(app: tuple[TestClient, Runtime],
                                                                            wrig: WRig) -> None:
    c, rt = app
    sid, _ = _create(c, "c4 ref o")
    rule = {"name": "ours recall", "status": "disabled",
            "conditions": [{"address": "/sensors/1/state/lastupdated", "operator": "dx"}],
            "actions": [{"address": f"/groups/{GROUP}/action", "method": "PUT", "body": {"scene": sid}}]}
    made = rt.writers[B].execute(Plan(B, "c4:ref", (Op(OpKind.create, Address(Class.rules, "$ref:r"), rule),)),
                                 principal="ace")
    rid = made.ops[0].addr.id
    url = f"/api/write/scene/{B}/{sid}/delete"
    r = c.post(url, json={"confirm": "c4 ref o"})
    assert r.status_code == 409, r.text
    j = r.json()
    assert j["code"] == "DEPENDENCY" and f"rules/{rid}" in j["detail"], j
    assert sid in wrig.fb.dump["scenes"]


def test_delete_and_edit_of_a_foreign_scene_are_403_scene_unchanged(app: tuple[TestClient, Runtime],
                                                                       wrig: WRig) -> None:
    c, _ = app
    sid = _foreign_scene(wrig)
    before = _scene_bytes(wrig, sid)
    name = wrig.fb.dump["scenes"][sid]["name"]
    url = f"/api/write/scene/{B}/{sid}/delete"
    d = c.post(url, json={"confirm": name})
    assert d.status_code == 403 and d.json()["code"] == "OWNERSHIP", d.text
    url = f"/api/write/scene/{B}/{sid}"
    e = c.post(url, json={"name": "x"})
    assert e.status_code == 403 and e.json()["code"] == "OWNERSHIP", e.text
    assert _scene_bytes(wrig, sid) == before


def test_delete_button_only_on_ours(app: tuple[TestClient, Runtime], wrig: WRig) -> None:
    c, _ = app
    sid, _ = _create(c, "c4 btn")
    ours = c.get(f"/scenes/middle/{sid}/edit").text
    assert 'data-act="delsheet"' in ours and "Delete can" in ours and "t be undone" in ours
    foreign = c.get(f"/scenes/middle/{_foreign_scene(wrig)}/edit").text
    assert 'data-act="delsheet"' not in foreign and 'id="delsheet"' not in foreign


# ---------------------------------------------------------------- Duplicate as mine

def test_duplicate_as_mine_copies_a_foreign_scene_foreign_untouched(app: tuple[TestClient, Runtime],
                                                                    wrig: WRig) -> None:
    c, _ = app
    sid = _foreign_scene(wrig)
    # a real bridge returns every scene's light-states on GET /scenes/<id>; the fixture fake stores none for its
    # iConnectHue scenes, so give this one what the bridge would hold
    wrig.fb.lightstates[sid] = {lid: {"on": True, "bri": 140, "ct": 366} for lid in wrig.fb.dump["scenes"][sid]["lights"]}
    before = _scene_bytes(wrig, sid)
    page = c.get(f"/scenes/middle/{sid}/edit").text
    assert "Duplicate as mine" in page and 'name="name"' not in page  # never edit-in-place
    url = f"/api/write/duplicate/{B}/{sid}"
    r = c.post(url, json={})
    assert r.status_code == 200, r.text
    op = r.json()["receipt"]["ops"][0]
    nid = op["addr"].split("/")[2]
    assert op["kind"] == "create" and nid != sid
    assert wrig.fb.dump["scenes"][nid]["owner"] == wrig.ours
    assert wrig.fb.dump["scenes"][nid]["lights"] == wrig.fb.dump["scenes"][sid]["lights"]
    assert wrig.fb.lightstates[nid] == wrig.fb.lightstates[sid]  # the copy is the source, not the lights now
    assert "made here" in c.get(f"/scenes/middle/{nid}/edit").text
    # the copy is ours: edit, then delete it; the foreign source never moves
    url = f"/api/write/scene/{B}/{nid}"
    assert c.post(url, json={"name": "c4 mine"}).status_code == 200
    url = f"/api/write/scene/{B}/{nid}/delete"
    assert c.post(url, json={"confirm": "c4 mine"}).status_code == 200
    assert nid not in wrig.fb.dump["scenes"]
    assert _scene_bytes(wrig, sid) == before
    assert not [w for w in wrig.fb.writes if w[1].startswith(f"/scenes/{sid}")]


def test_duplicate_refuses_a_light_it_cannot_copy_exactly(app: tuple[TestClient, Runtime], wrig: WRig) -> None:
    """A light with no stored light-state (a create would capture it as it is
    NOW) or with a setting the create cannot carry (an effect; colour only as hue/sat) is refused by name."""
    c, _ = app
    sid = _foreign_scene(wrig)
    lights = wrig.fb.dump["scenes"][sid]["lights"]
    n = len(wrig.fb.writes)
    wrig.fb.lightstates.pop(sid, None)  # the fixture's iConnectHue scenes: no stored light-states
    url = f"/api/write/duplicate/{B}/{sid}"
    r = c.post(url, json={})
    assert r.status_code == 400 and r.json()["reason"] == "duplicate_incomplete", r.text
    assert f"light {lights[0]}: no stored light-state" in r.json()["detail"]
    wrig.fb.lightstates[sid] = {lid: {"on": True, "bri": 10, "effect": "colorloop"} for lid in lights}
    url = f"/api/write/duplicate/{B}/{sid}"
    r = c.post(url, json={})
    assert r.status_code == 400 and "['effect']" in r.json()["detail"], r.text
    wrig.fb.lightstates[sid] = {lid: {"on": True, "bri": 10, "hue": 100, "sat": 200} for lid in lights}
    url = f"/api/write/duplicate/{B}/{sid}"
    r = c.post(url, json={})
    assert r.status_code == 400 and "['hue', 'sat']" in r.json()["detail"], r.text
    assert len(wrig.fb.writes) == n  # every refusal before anything was sent
    # xy beside its hue/sat, and `effect: none`, are the same colour: copied as xy
    wrig.fb.lightstates[sid] = {lid: {"on": True, "bri": 10, "xy": [0.3, 0.3], "hue": 1, "sat": 2, "effect": "none"}
                                for lid in lights}
    url = f"/api/write/duplicate/{B}/{sid}"
    r = c.post(url, json={})
    assert r.status_code == 200, r.text
    nid = r.json()["receipt"]["ops"][0]["addr"].split("/")[2]
    assert wrig.fb.lightstates[nid] == {lid: {"on": True, "bri": 10, "xy": [0.3, 0.3]} for lid in lights}


def test_delete_name_check_and_pinned_tag_come_from_one_read(wrig: WRig, monkeypatch: pytest.MonkeyPatch) -> None:
    """The typed name is checked against the read whose tag the delete pins. If the id holds
    another scene by write time (the stale read below), the writer refuses identity_mismatch; nothing is deleted."""
    c = DirectControl({B: wrig.w}, principal="ace")
    a = c.create_scene(B, "c4 stale", [LIGHT]).ops[0].addr.id
    stale = c.read_scene(B, a)
    assert stale is not None
    other = c.create_scene(B, "c4 other", [LIGHT]).ops[0].addr.id
    wrig.fb.dump["scenes"][a]["appdata"] = dict(wrig.fb.dump["scenes"][other]["appdata"])  # id now holds another tag
    real = DirectControl.read_scene
    reads = iter([stale])  # the FIRST read is stale (it raced); any later read sees the bridge as it is now
    monkeypatch.setattr(DirectControl, "read_scene", lambda self, b, s: next(reads, None) or real(self, b, s))
    with pytest.raises(WriteRefused) as e:
        c.delete_scene(B, a, confirm=f"delete /scenes/{a}", name="c4 stale")
    assert e.value.code is Code.OWNERSHIP and e.value.reason == "identity_mismatch", e.value
    assert a in wrig.fb.dump["scenes"]
    with pytest.raises(WriteRefused) as e:
        c.delete_scene(B, a, confirm=f"delete /scenes/{a}", name="not it")
    assert e.value.code is Code.CONFIRM


# ---------------------------------------------------------------- try it / discard

def test_try_lights_is_one_plan_one_receipt_and_discard_restores(wrig: WRig) -> None:
    c = DirectControl({B: wrig.w}, principal="ace")
    lights = [i for i in wrig.fb.dump["groups"]["1"]["lights"]][:3] if "1" in wrig.fb.dump["groups"] else [LIGHT]
    lights = list(dict.fromkeys([LIGHT, *lights]))
    pre = {i: dict(wrig.fb.dump["lights"][i]["state"]) for i in lights}
    rec = c.try_lights(B, {i: {"on": True, "bri": 33} for i in lights})
    assert [o.addr.id for o in rec.ops] == lights and all(o.kind is OpKind.modify for o in rec.ops)
    assert all(o.outcome is OpOutcome.ok and o.pre_image for o in rec.ops), rec.ops
    assert all(wrig.fb.dump["lights"][i]["state"]["bri"] == 33 for i in lights)
    c.revert(B, rec.receipt_id)
    for i in lights:
        assert {k: wrig.fb.dump["lights"][i]["state"].get(k) for k in ("on", "bri")} == \
            {k: pre[i].get(k) for k in ("on", "bri")}


def test_try_route_returns_one_receipt_and_discard_route_reverts(app: tuple[TestClient, Runtime],
                                                                 wrig: WRig) -> None:
    c, _ = app
    pre = dict(wrig.fb.dump["lights"][LIGHT]["state"])
    url = f"/api/write/try/{B}"
    r = c.post(url, json={"lightstates": {LIGHT: {"on": True, "bri": 44, "ct": 300}}})
    assert r.status_code == 200, r.text
    rec = r.json()["receipt"]
    assert len(rec["ops"]) == 1 and rec["ops"][0]["addr"] == f"/lights/{LIGHT}/state"
    url = f"/api/write/revert/{B}/{rec['receipt_id']}"
    assert c.post(url).status_code == 200
    assert wrig.fb.dump["lights"][LIGHT]["state"]["bri"] == pre["bri"]
    url = f"/api/write/try/{B}"
    bad = c.post(url, json={"lightstates": {LIGHT: {"on": True, "name": "x"}}})
    assert bad.status_code == 400


def test_try_partial_failure_keeps_accepted_ops_and_names_failed_lights(app: tuple[TestClient, Runtime],
                                                                        wrig: WRig) -> None:
    c, _ = app
    other = next(i for i in wrig.fb.dump["lights"] if i != LIGHT)

    def reject(m: str, p: str, b: Any) -> Any:
        if m == "PUT" and p == f"/lights/{other}/state":
            return [{"error": {"type": 201, "address": p + "/bri", "description": "not modifiable"}}]
        return None
    wrig.fb.reject_next = reject
    url = f"/api/write/try/{B}"
    r = c.post(url, json={"lightstates": {LIGHT: {"on": True, "bri": 51},
                                                             other: {"on": True, "bri": 51}}})
    wrig.fb.reject_next = None
    assert r.status_code == 502, r.text
    j = r.json()
    assert j["failed"] == [other] and j["unsure"] == [] and j["revertible"] is True, j
    rid = j["detail"]
    assert wrig.fb.dump["lights"][LIGHT]["state"]["bri"] == 51
    url = f"/api/write/revert/{B}/{rid}"
    assert c.post(url).status_code == 200  # the accepted op stays revertible


def test_try_reports_an_unverified_light_as_unsure_not_failed(wrig: WRig) -> None:
    """An op the receipt closed as `unknown` / `lost_race` may be on the light; it is reported
    as unsure (Discard may not restore it), never as "not applied". Only an `ok` op makes the trial revertible."""
    other = next(i for i in wrig.fb.dump["lights"] if i != LIGHT)
    real = wrig.fb.v1_write

    def landed_then_lost(method: str, path: str, body: Any) -> tuple[int, Any]:
        out = real(method, path, body)
        if method == "PUT" and path.endswith(f"/lights/{LIGHT}/state"):
            wrig.fb.dump["lights"][LIGHT]["state"]["bri"] = 7  # another client wins the light before readback
        if method == "PUT" and path.endswith(f"/lights/{other}/state"):
            return 200, [{"error": {"type": 901, "address": f"/lights/{other}/state", "description": "internal"}}]
        return out
    wrig.fb.v1_write = landed_then_lost  # type: ignore[method-assign]
    try:
        with pytest.raises(TryFailed) as e:
            DirectControl({B: wrig.w}, principal="ace").try_lights(B, {LIGHT: {"on": True, "bri": 52},
                                                                        other: {"on": True, "bri": 52}})
    finally:
        wrig.fb.v1_write = real  # type: ignore[method-assign]
    assert e.value.unsure == [LIGHT] and e.value.failed == [other], vars(e.value)
    assert other not in e.value.unsure and e.value.revertible is False, vars(e.value)


def test_try_that_completes_with_a_lost_race_is_reported_unsure(wrig: WRig) -> None:
    """Control allows `lost_race` / `unknown` outcomes, so a
    batch can COMPLETE with a light the receipt cannot vouch for. That is never \"on the lights now\": it raises
    TryFailed naming the light as unsure, and Discard stays offered for the `ok` rest."""
    other = next(i for i in wrig.fb.dump["lights"] if i != LIGHT)
    real = wrig.fb.v1_write

    def lost(method: str, path: str, body: Any) -> tuple[int, Any]:
        out = real(method, path, body)
        if method == "PUT" and path.endswith(f"/lights/{LIGHT}/state"):
            wrig.fb.dump["lights"][LIGHT]["state"]["bri"] = 7  # another client wins the light before readback
        return out
    wrig.fb.v1_write = lost  # type: ignore[method-assign]
    try:
        with pytest.raises(TryFailed) as e:
            DirectControl({B: wrig.w}, principal="ace").try_lights(B, {LIGHT: {"on": True, "bri": 53},
                                                                        other: {"on": True, "bri": 53}})
    finally:
        wrig.fb.v1_write = real  # type: ignore[method-assign]
    assert e.value.failed == [] and e.value.unsure == [LIGHT] and e.value.revertible is True, vars(e.value)


def test_try_verdict_unknown_makes_the_trial_not_discardable() -> None:
    """The writer refuses the WHOLE revert of a receipt holding an `unknown` op (without a
    typed force), so an `ok` op beside it does not make Discard available."""
    from hue_bridge_ui.control import try_verdict
    assert try_verdict(["1", "2"], {"1": OpOutcome.ok, "2": OpOutcome.unknown}) == ([], ["2"], False)
    assert try_verdict(["1", "2"], {"1": OpOutcome.ok, "2": OpOutcome.lost_race}) == ([], ["2"], True)
    assert try_verdict(["1", "2"], {"1": OpOutcome.ok}) == (["2"], [], True)
    assert try_verdict(["1"], {"1": OpOutcome.ok}) == ([], [], True)


def _mixed(wrig: WRig, lid: str, refuse: str) -> Any:
    """A v1 write hook: a PUT on `lights/<lid>/state` applies every key but `refuse` and answers with the bridge's
    mixed success/error envelope (measured shape: one entry per key)."""
    real = wrig.fb.v1_write

    def hook(method: str, path: str, body: Any) -> tuple[int, Any]:
        if method == "PUT" and path.endswith(f"/lights/{lid}/state") and isinstance(body, dict) and refuse in body:
            real(method, path, {k: v for k, v in body.items() if k != refuse})
            base = f"/lights/{lid}/state"
            return 200, [{"success": {f"{base}/{k}": v}} for k, v in body.items() if k not in (refuse, "transitiontime")] \
                + [{"error": {"type": 201, "address": f"{base}/{refuse}", "description": "not modifiable"}}]
        return real(method, path, body)
    return hook


def test_try_names_the_attribute_the_bridge_refused_on_an_applied_light(app: tuple[TestClient, Runtime],
                                                                        wrig: WRig) -> None:
    """A mixed success/error PUT closes `ok` with a narrowed mask. Reducing the result to light
    ids hid the refusal ("on the lights" with bri never set); the Try result names it per light."""
    c, _ = app
    real = wrig.fb.v1_write
    wrig.fb.v1_write = _mixed(wrig, LIGHT, "bri")  # type: ignore[method-assign]
    try:
        url = f"/api/write/try/{B}"
        r = c.post(url, json={"lightstates": {LIGHT: {"on": True, "bri": 61}}})
    finally:
        wrig.fb.v1_write = real  # type: ignore[method-assign]
    assert r.status_code == 502, r.text
    j = r.json()
    assert j["refused"] == {LIGHT: ["bri"]} and j["failed"] == [] and j["revertible"] is True, j


def test_discard_that_does_not_put_a_light_back_names_it(app: tuple[TestClient, Runtime], wrig: WRig) -> None:
    """A Discard (revert) the bridge rejects part-way, or that it applies only in part, is a
    502 naming the lights that are NOT back, never a 200 the UI reads as "the lights are back"."""
    c, _ = app
    other = next(i for i in wrig.fb.dump["lights"] if i != LIGHT)
    for mode in ("rejected", "mixed"):
        url = f"/api/write/try/{B}"
        r = c.post(url, json={"lightstates": {LIGHT: {"on": True, "bri": 62}, other: {"on": True, "bri": 62}}})
        assert r.status_code == 200, r.text
        rid = r.json()["receipt"]["receipt_id"]
        real = wrig.fb.v1_write
        if mode == "rejected":
            def reject(m: str, p: str, b: Any) -> Any:
                if m == "PUT" and p == f"/lights/{other}/state":
                    return [{"error": {"type": 201, "address": p, "description": "not modifiable"}}]
                return None
            wrig.fb.reject_next = reject
        else:
            wrig.fb.v1_write = _mixed(wrig, other, "bri")  # type: ignore[method-assign]
        try:
            url = f"/api/write/revert/{B}/{rid}"
            d = c.post(url)
        finally:
            wrig.fb.reject_next = None
            wrig.fb.v1_write = real  # type: ignore[method-assign]
        assert d.status_code == 502, (mode, d.text)
        # the inverse runs in reverse op order: `other` first, and a rejection stops the plan, so LIGHT is never
        # sent. Mixed: `other` closes `ok` with bri refused, and is still NOT back (its narrowed mask)
        assert sorted(d.json()["not_back"]) == sorted([LIGHT, other]), (mode, d.json())
        assert wrig.fb.dump["lights"][LIGHT]["state"]["bri"] == 62
        # restore the light for the next arm (outside the receipt chain, as another app would)
        wrig.fb.dump["lights"][other]["state"]["bri"] = 1


def test_discard_after_another_app_changed_one_light_puts_the_rest_back(app: tuple[TestClient, Runtime],
                                                                         wrig: WRig) -> None:
    """Another app changing ONE light of a multi-light trial does not take the others out of
    the trial. Discard puts back every light nobody else touched, leaves the changed one as that app set it, and
    names it (409 DIVERGED `discard_partial`, `changed` + `restored`), so the page can drop the handle honestly."""
    c, _ = app
    other = next(i for i in wrig.fb.dump["lights"] if i != LIGHT)
    pre = {i: dict(wrig.fb.dump["lights"][i]["state"]) for i in (LIGHT, other)}
    url = f"/api/write/try/{B}"
    r = c.post(url, json={"lightstates": {LIGHT: {"on": True, "bri": 63}, other: {"on": True, "bri": 63}}})
    assert r.status_code == 200, r.text
    rid = r.json()["receipt"]["receipt_id"]
    wrig.fb.dump["lights"][other]["state"]["bri"] = 9  # another app takes `other` after the try
    url = f"/api/write/revert/{B}/{rid}"
    d = c.post(url)
    assert d.status_code == 409, d.text
    j = d.json()
    assert (j["code"], j["reason"], j["changed"], j["restored"]) == ("DIVERGED", "discard_partial", [other], [LIGHT]), j
    assert wrig.fb.dump["lights"][LIGHT]["state"]["bri"] == pre[LIGHT]["bri"]  # put back
    assert wrig.fb.dump["lights"][other]["state"]["bri"] == 9  # the other app's value is left alone
    again = c.post(url)  # the trial is finished: a second Discard has nothing of ours left to put back
    assert again.status_code == 409 and again.json()["restored"] == [], again.text
    assert wrig.fb.dump["lights"][other]["state"]["bri"] == 9


def test_partial_discard_does_not_call_a_half_restored_light_back(app: tuple[TestClient, Runtime],
                                                                   wrig: WRig) -> None:
    """The rest of a partial Discard is verified like any revert. Another app changes LIGHT; the
    bridge refuses bri in `other`'s inverse (mixed PUT): `other` is NOT back, so the answer is a 502 naming it (and
    not LIGHT, which the other app owns now), never a DiscardPartial listing it as restored."""
    c, _ = app
    other = next(i for i, lt in wrig.fb.dump["lights"].items() if i != LIGHT and "ct" in lt["state"])
    url = f"/api/write/try/{B}"
    r = c.post(url, json={"lightstates": {LIGHT: {"on": True, "bri": 41, "ct": 300},
                                          other: {"on": True, "bri": 41, "ct": 300}}})
    assert r.status_code == 200, r.text
    rid = r.json()["receipt"]["receipt_id"]
    wrig.fb.dump["lights"][LIGHT]["state"]["bri"] = 9  # another app takes LIGHT after the try
    real = wrig.fb.v1_write
    wrig.fb.v1_write = _mixed(wrig, other, "bri")  # type: ignore[method-assign]
    try:
        url = f"/api/write/revert/{B}/{rid}"
        d = c.post(url)
    finally:
        wrig.fb.v1_write = real  # type: ignore[method-assign]
    assert d.status_code == 502, d.text
    assert d.json()["not_back"] == [other], d.json()
    assert wrig.fb.dump["lights"][other]["state"]["bri"] == 41  # bri really is still the trial's


def test_discard_with_a_refused_attribute_is_not_back(app: tuple[TestClient, Runtime], wrig: WRig) -> None:
    """Refuted here: a one-light Discard whose inverse PUT the bridge answers
    mixed (`on` taken, `bri` refused) is not a 200. The writer raises on the error entry, so the route answers 502
    naming the light, and the page keeps Discard."""
    c, _ = app
    wrig.fb.dump["lights"][LIGHT]["state"].update({"on": False, "bri": 100})
    url = f"/api/write/try/{B}"
    r = c.post(url, json={"lightstates": {LIGHT: {"on": True, "bri": 41}}})
    assert r.status_code == 200, r.text
    rid = r.json()["receipt"]["receipt_id"]
    real = wrig.fb.v1_write
    wrig.fb.v1_write = _mixed(wrig, LIGHT, "bri")  # type: ignore[method-assign]
    try:
        url = f"/api/write/revert/{B}/{rid}"
        d = c.post(url)
    finally:
        wrig.fb.v1_write = real  # type: ignore[method-assign]
    assert d.status_code == 502 and d.json()["not_back"] == [LIGHT], d.text
    assert (wrig.fb.dump["lights"][LIGHT]["state"]["on"], wrig.fb.dump["lights"][LIGHT]["state"]["bri"]) == (False, 41)


def test_retried_partial_discard_finishes_a_light_its_first_attempt_half_restored(app: tuple[TestClient, Runtime],
                                                                                  wrig: WRig) -> None:
    """A partial Discard that put `other`'s ct back but had bri refused leaves `other` off the
    trial post-image BY OUR OWN WRITE. The retry must not read that as another app's change: it finishes `other`
    (bri back) and names only LIGHT, which another app really changed."""
    c, _ = app
    other = next(i for i, lt in wrig.fb.dump["lights"].items() if i != LIGHT and "ct" in lt["state"])
    for i in (LIGHT, other):
        wrig.fb.dump["lights"][i]["state"].update({"on": True, "bri": 100, "ct": 300, "colormode": "ct"})
    url = f"/api/write/try/{B}"
    r = c.post(url, json={"lightstates": {i: {"on": True, "bri": 41, "ct": 400} for i in (LIGHT, other)}})
    assert r.status_code == 200, r.text
    rid = r.json()["receipt"]["receipt_id"]
    wrig.fb.dump["lights"][LIGHT]["state"]["bri"] = 9  # another app takes LIGHT after the try
    real = wrig.fb.v1_write
    wrig.fb.v1_write = _mixed(wrig, other, "bri")  # type: ignore[method-assign]
    url = f"/api/write/revert/{B}/{rid}"
    try:
        first = c.post(url)
    finally:
        wrig.fb.v1_write = real  # type: ignore[method-assign]
    assert first.status_code == 502 and first.json()["not_back"] == [other], first.text
    assert (wrig.fb.dump["lights"][other]["state"]["ct"], wrig.fb.dump["lights"][other]["state"]["bri"]) == (300, 41)
    again = c.post(url)
    assert again.status_code == 409, again.text
    j = again.json()
    assert (j["reason"], j["changed"], j["restored"]) == ("discard_partial", [LIGHT], [other]), j
    assert (wrig.fb.dump["lights"][other]["state"]["ct"], wrig.fb.dump["lights"][other]["state"]["bri"]) == (300, 100)
    assert wrig.fb.dump["lights"][LIGHT]["state"]["bri"] == 9


def test_retried_discard_across_a_colour_mode_switch_finishes_not_blames(app: tuple[TestClient, Runtime],
                                                                          wrig: WRig) -> None:
    """The trial moved a ct-mode light to xy; the first Discard puts ct back but has bri refused.
    The retry's preflight names `xy` too, a key neither the pre-try nor the live state carries in ct mode: that is
    not another app's change. Nobody else touched the light, so the retry finishes it (200) and bri is back."""
    c, _ = app
    wrig.fb.dump["lights"][LIGHT]["state"].update({"on": True, "bri": 100, "ct": 300, "colormode": "ct"})
    url = f"/api/write/try/{B}"
    r = c.post(url, json={"lightstates": {LIGHT: {"on": True, "bri": 41, "xy": [0.5, 0.41]}}})
    assert r.status_code == 200, r.text
    rid = r.json()["receipt"]["receipt_id"]
    real = wrig.fb.v1_write
    wrig.fb.v1_write = _mixed(wrig, LIGHT, "bri")  # type: ignore[method-assign]
    url = f"/api/write/revert/{B}/{rid}"
    try:
        first = c.post(url)
    finally:
        wrig.fb.v1_write = real  # type: ignore[method-assign]
    assert first.status_code == 502 and first.json()["not_back"] == [LIGHT], first.text
    st = wrig.fb.dump["lights"][LIGHT]["state"]
    assert (st["colormode"], st["ct"], st["bri"]) == ("ct", 300, 41)
    again = c.post(url)
    assert again.status_code == 200, again.text
    st = wrig.fb.dump["lights"][LIGHT]["state"]
    assert (st["colormode"], st["ct"], st["bri"]) == ("ct", 300, 100)


def test_set_all_white_is_mirrored_like_every_white_bar() -> None:
    """The set-all white bar runs warm-to-cool left to right like every `.ctbar`, so its value
    goes through ctMirror, and its initial thumb sits at the mirror of the 370 mired default."""
    js = (Path(__file__).parents[2] / "hue_bridge_ui/web/static/app.js").read_text(encoding="utf-8")
    assert 'ct = ctMirror(+sa.querySelector("[data-a=ct]").value, 153, 500)' in js
    html = (Path(__file__).parents[2] / "hue_bridge_ui/web/templates/scene_edit.html").read_text(encoding="utf-8")
    assert f'min="153" max="500" value="{153 + 500 - 370}" data-a="ct"' in html


def test_delete_sheet_follows_a_saved_rename() -> None:
    """After a rename is saved, the delete sheet asks for the NEW name (the server compares the
    typed name with the bridge's), in its check and in its title."""
    js = (Path(__file__).parents[2] / "hue_bridge_ui/web/static/app.js").read_text(encoding="utf-8")
    assert "renamed(saved)" in js and "sf.dataset.name = n" in js and 'getElementById("delsheet-t").textContent' in js


def test_editor_renders_set_all_try_and_discard(app: tuple[TestClient, Runtime], wrig: WRig) -> None:
    c, _ = app
    sid, _ = _create(c, "c4 ed")
    page = c.get(f"/scenes/middle/{sid}/edit").text
    assert 'class="setall"' in page and "Apply to all lights" in page
    assert 'data-act="try"' in page and 'data-act="discard"' in page
    new = c.get(f"/scenes/new?room=middle/{GROUP}").text
    assert "Apply to all lights" in new and 'data-act="try"' in new


# ---------------------------------------------------------------- same-name cue, capacity guard

def test_same_name_scenes_in_one_group_collapse_or_say_what_differs(app: tuple[TestClient, Runtime],
                                                                     wrig: WRig) -> None:
    """Identical same-name copies show as one card (this replaced an older short-id cue). Owner request
    2026-11-22, no colour words: copies that store something different are told apart by their strips, with no
    cue line and never an id fragment."""
    c, rt = app
    a, _ = _create(c, "c4 twin")
    b, _ = _create(c, "c4 twin")
    while rt.pollers[B].scene_pass():  # the poll thread's light-state reads
        pass
    page = c.get(f"/scenes?room=middle/{GROUP}").text
    assert page.count('<div class="t">c4 twin</div>') == 1 and "2 identical copies" in page
    url = f"/api/write/scene/{B}"
    r = c.post(url, json={"name": "c4 twin", "lights": [LIGHT], "lightstates": {LIGHT: {"on": True, "bri": 120, "ct": 200}}})
    assert r.status_code == 200, r.text
    third = r.json()["receipt"]["ops"][0]["addr"].split("/")[2]
    while rt.pollers[B].scene_pass():
        pass
    page = c.get(f"/scenes?room=middle/{GROUP}").text
    assert page.count('<div class="t">c4 twin</div>') == 2
    assert not re.findall(r'<div class="t">c4 twin</div><div class="cue">', page)  # no colour-word cue
    assert "3350 K" not in page and "5000 K" not in page
    strips = re.findall(r'<div class="sw ([^"]*)"></div>(?:(?!<div class="sw ).)*?<div class="t">c4 twin</div>',
                        page, re.S)
    assert len(strips) == 2 and strips[0] != strips[1], strips  # the strips tell them apart
    assert not any(f"{i[:4]}" in page.split("c4 twin", 1)[1].split("</div></div>", 1)[0] for i in (a, b, third))


def test_capacity_guard_disables_save_when_no_usable_scene_slots(app: tuple[TestClient, Runtime],
                                                                 wrig: WRig) -> None:
    c, rt = app
    page = c.get(f"/scenes/new?room=middle/{GROUP}").text
    assert "has no scene slots Hue Bridge UI may use" not in page
    used = len(wrig.fb.dump["scenes"])
    wrig.fb.dump["_capabilities"]["scenes"]["total"] = used + 5  # available 5 = the reserve: usable 0
    rt.refresh(B)
    page = c.get(f"/scenes/new?room=middle/{GROUP}").text
    assert "Middle has no scene slots Hue Bridge UI may use" in page
    assert 'data-act="save" disabled' in page
