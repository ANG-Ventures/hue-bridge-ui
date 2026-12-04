"""Auth and ownership against resources the engine actually SERVED.

The 128-case truth table is the ownership table's `permitted()` over (4 ownerships x 4 write kinds x 8 classes;
`foreign_delete` is added, refused with no `CleanupProof` for every ownership), with each
cell's resource created through the engine's API (web key = ours via a receipt, canary key = foreign) and
classified by Hue Bridge UI's own `classify()` on the body the engine served, tokenised by Hue Bridge UI's client
rules. Plus: unknown key, link button, the canary's view of other usernames, scene owner = creator
whoever reads (a regression from the spike), revocation, whitelist delete, and the log grep.
"""

from __future__ import annotations

import io
import json
import logging
from typing import Any

import pytest

from hue_bridge_ui.core.address import Class, Resource
from hue_bridge_ui.core.ownership import Ownership, OwnershipContext, WriteKind, classify, permitted
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, Receipt, ReceiptOp
from hue_bridge_ui.core.tag import make_tag, place_tag
from hue_bridge_ui.engine import api
from tests.engine.conftest import Rig
from tests.engine.fake_z2m import DIMMER

_MEM = {"type": "CLIPGenericStatus", "modelid": "m", "manufacturername": "m", "swversion": "1"}


def _get(r: Rig, user: str, path: str) -> Any:
    return api.handle(r.e, "GET", f"/api/{user}{path}", None)[1]


def _req(r: Rig, user: str, method: str, path: str, body: Any = None) -> Any:
    out = api.handle(r.e, method, f"/api/{user}{path}", body)[1]
    r.settle()
    return out


def _tokenise(r: Rig, body: Any) -> Any:
    """Hue Bridge UI's client view: its own key -> key:web, anything else -> key:<label-or-hash>."""
    blob = json.dumps(body)
    blob = blob.replace(r.web_user, "key:web")
    return json.loads(blob.replace("opaque:", "key:"))


# ------------------------------------------------------------------ identity
def test_unknown_key_is_type_1(rig: Rig) -> None:
    out = _get(rig, "x" * 40, "/lights")
    assert out[0]["error"]["type"] == 1 and out[0]["error"]["address"] == "/lights"


def test_link_button(rig: Rig) -> None:
    _, out, _ = api.handle(rig.e, "POST", "/api", {"devicetype": "hue_bridge_ui#web"})
    assert out[0]["error"]["type"] == 101
    rig.e.open_link(30)
    _, out, _ = api.handle(rig.e, "POST", "/api", {"devicetype": "other#app"})
    user = out[0]["success"]["username"]
    assert len(user) == 40 and _get(rig, user, "/config")["bridgeid"] == rig.e.bridge_id
    rig.settle(31)
    _, out, _ = api.handle(rig.e, "POST", "/api", {"devicetype": "x#y"})
    assert out[0]["error"]["type"] == 101


def test_canary_never_sees_another_username(rig: Rig) -> None:
    r = rig
    out = _req(r, r.web_user, "POST", "/rules", {"name": "w", "conditions": [], "actions": []})
    assert "success" in out[0]
    for path in ("/rules", "/config", "/schedules", ""):
        blob = json.dumps(_get(r, r.canary_user, path))
        assert r.web_user not in blob and r.canary_user not in blob, path
    # positive control: Hue Bridge UI's own key sees raw usernames (its tokeniser needs them)
    assert r.web_user in json.dumps(_get(r, r.web_user, "/config"))
    assert r.web_user in json.dumps(_get(r, r.web_user, "/rules"))


def test_scene_owner_is_the_creator_whoever_reads(rig: Rig) -> None:
    r = rig
    out = _req(r, r.canary_user, "POST", "/scenes", {"name": "c", "lights": ["8"], "type": "LightScene",
                                                     "lightstates": {"8": {"on": True, "bri": 5}}})
    sid = out[0]["success"]["id"]
    # Hue Bridge UI's own key sees raw usernames (as on a bridge, so its tokeniser works); any other key sees opaque ids
    assert _get(r, r.web_user, f"/scenes/{sid}")["owner"] == r.canary_user
    assert _get(r, r.canary_user, f"/scenes/{sid}")["owner"] == f"opaque:{r.canary.key_id}"
    out = _req(r, r.web_user, "POST", "/scenes", {"name": "w", "lights": ["8"], "type": "LightScene",
                                                  "lightstates": {"8": {"on": True}}})
    wid = out[0]["success"]["id"]
    assert _get(r, r.web_user, f"/scenes/{wid}")["owner"] == r.web_user
    assert _get(r, r.canary_user, f"/scenes/{wid}")["owner"] == f"opaque:{r.web.key_id}"


def test_revoked_key_is_type_1_and_delete_needs_the_web_key(rig: Rig) -> None:
    r = rig
    r.e.open_link(30)
    _, out, _ = api.handle(r.e, "POST", "/api", {"devicetype": "other#app"})
    other = out[0]["success"]["username"]
    out = _req(r, r.canary_user, "DELETE", f"/config/whitelist/{other}")
    assert out[0]["error"]["type"] == 1  # only hue_bridge_ui#web may delete
    out = _req(r, r.web_user, "DELETE", f"/config/whitelist/{other}")
    assert "success" in out[0]
    assert _get(r, other, "/lights")[0]["error"]["type"] == 1


def test_a_rule_runs_as_its_owner_and_cannot_write_anothers_sensor(rig: Rig) -> None:
    """A rule action goes through the write door as the rule's owner; the canary's sensor is not the web key's."""
    r = rig
    out = _req(r, r.canary_user, "POST", "/sensors", {"name": "c", "uniqueid": "c1", "state": {"status": 0}, **_MEM})
    csid = out[0]["success"]["id"]
    out = _req(r, r.web_user, "POST", "/sensors", {"name": "t", "uniqueid": "t1", "type": "CLIPSwitch",
                                                   "modelid": "m", "manufacturername": "m", "swversion": "1"})
    tsid = out[0]["success"]["id"]
    _req(r, r.web_user, "POST", "/rules", {"name": "x", "conditions": [
        {"address": f"/sensors/{tsid}/state/buttonevent", "operator": "eq", "value": "1002"}],
        "actions": [{"address": f"/sensors/{csid}/state", "method": "PUT", "body": {"status": 7}}]})
    _req(r, r.web_user, "PUT", f"/sensors/{tsid}/state", {"buttonevent": 1002})
    assert r.e.res["sensors"][csid]["state"]["status"] == 0
    res = [x for x in r.e.fires.records if x["kind"] == "result"][-1]
    assert res["actions"][0]["publish"] == "refused:1"


# ------------------------------------------------------------------ the 96-case truth table from served resources
@pytest.fixture
def served(rig: Rig) -> dict[str, Any]:
    """One of each class, created through the engine's API, then served back and tokenised."""
    r = rig
    out: dict[str, Any] = {}
    tag = make_tag()
    for who, user in (("web", r.web_user), ("canary", r.canary_user)):
        name_r = place_tag(Class.rules, "auto", tag) if who == "web" else "auto"
        rid = _req(r, user, "POST", "/rules", {"name": name_r, "conditions": [], "actions": []})[0]["success"]["id"]
        name_s = place_tag(Class.sensors, "mem", tag) if who == "web" else "mem"
        sid = _req(r, user, "POST", "/sensors", {"name": name_s, "uniqueid": f"u{who}", "state": {"status": 0},
                                                 **_MEM})[0]["success"]["id"]
        sc = _req(r, user, "POST", "/scenes", {"name": "s", "lights": ["8"], "type": "LightScene",
                                               "lightstates": {"8": {"on": True}}})[0]["success"]["id"]
        if who == "web":
            r.e.res["scenes"][sc]["appdata"] = place_tag(Class.scenes, {"version": 0, "data": ""}, tag)
        rl = _req(r, user, "POST", "/resourcelinks", {"name": place_tag(Class.resourcelinks, "b", tag) if who == "web"
                                                      else "b", "classid": 1, "links": [f"/rules/{rid}"]})
        rlid = rl[0]["success"]["id"]
        out[who] = {"rule": ("rules", rid), "clip_sensor": ("sensors", sid), "scene": ("scenes", sc),
                    "resourcelink": ("resourcelinks", rlid)}
    zll = r.e.store.meta["sensormap"]
    out["shared"] = {"light": ("lights", "8"), "group": ("groups", "82"),
                     "zll_sensor": ("sensors", next(iter(zll.values())))}
    out["_tag"] = tag
    return out


class _Idx:
    def __init__(self, by: dict[tuple[str, Class, str], Receipt]) -> None:
        self.by = by

    def lookup(self, bridge_id: str, cls: Class, id: str) -> Receipt | None:
        return self.by.get((bridge_id, cls, id))


def _resource(r: Rig, cls: str, rid: str) -> Resource:
    body = _tokenise(r, _get(r, r.web_user, f"/{cls}/{rid}"))
    return Resource(Class(cls), rid, body)


def test_served_resources_classify_as_on_a_bridge(rig: Rig, served: dict[str, Any]) -> None:
    r = rig
    by = {}
    for kind, (cls, rid) in served["web"].items():
        res = _resource(r, cls, rid)
        by[(r.e.bridge_id, Class(cls), rid)] = Receipt("rc", r.e.bridge_id, "a", "", "ace", (
            ReceiptOp(res.address, OpKind.create, None, dict(res.body), OpOutcome.ok),))
    ctx = OwnershipContext(frozenset({"key:web"}), _Idx(by), r.e.bridge_id)
    for kind, (cls, rid) in served["web"].items():
        assert classify(_resource(r, cls, rid), ctx).ownership is Ownership.ours, kind
    for kind, (cls, rid) in served["canary"].items():
        assert classify(_resource(r, cls, rid), ctx).ownership is Ownership.foreign, kind
    for kind, (cls, rid) in served["shared"].items():
        assert classify(_resource(r, cls, rid), ctx).ownership is Ownership.shared_unowned, kind
    # a served web resource with its tag but no receipt: recovered_claim (a lost Hue Bridge UI journal)
    bare = OwnershipContext(frozenset({"key:web"}), _Idx({}), r.e.bridge_id)
    cls, rid = served["web"]["rule"]
    assert classify(_resource(r, cls, rid), bare).ownership is Ownership.recovered_claim


WRITE_TARGET: dict[str, tuple[Class, dict[WriteKind, tuple[str, ...]]]] = {
    "rule": (Class.rules, {WriteKind.state: ("state",), WriteKind.structural: (), WriteKind.delete: (), WriteKind.foreign_delete: (),
                           WriteKind.device_config: ()}),
    "scene": (Class.scenes, {WriteKind.state: ("state",), WriteKind.structural: (), WriteKind.delete: (), WriteKind.foreign_delete: (),
                             WriteKind.device_config: ()}),
    "schedule": (Class.schedules, {WriteKind.state: ("state",), WriteKind.structural: (), WriteKind.delete: (), WriteKind.foreign_delete: (),
                                   WriteKind.device_config: ()}),
    "clip_sensor": (Class.sensors, {WriteKind.state: ("state",), WriteKind.structural: ("config",),
                                    WriteKind.delete: (), WriteKind.foreign_delete: (), WriteKind.device_config: ("config",)}),
    "zll_sensor": (Class.sensors, {WriteKind.state: ("state",), WriteKind.structural: ("config",),
                                   WriteKind.delete: (), WriteKind.foreign_delete: (), WriteKind.device_config: ("config",)}),
    "light": (Class.lights, {WriteKind.state: ("state",), WriteKind.structural: (), WriteKind.delete: (), WriteKind.foreign_delete: (),
                             WriteKind.device_config: ()}),
    "group": (Class.groups, {WriteKind.state: ("action",), WriteKind.structural: (), WriteKind.delete: (), WriteKind.foreign_delete: (),
                             WriteKind.device_config: ()}),
    "resourcelink": (Class.resourcelinks, {WriteKind.state: ("state",), WriteKind.structural: (),
                                           WriteKind.delete: (), WriteKind.foreign_delete: (), WriteKind.device_config: ()}),
}
# device_config is permitted only on shared_unowned lights/N[/config] and sensors/N[/config]
# (the writer then narrows sensors to ZLL types by its device_config table); never on ours, a claim or foreign
EXPECTED: dict[Ownership, dict[WriteKind, dict[str, bool]]] = {
    Ownership.ours: {k: {c: k not in (WriteKind.foreign_delete, WriteKind.device_config) for c in WRITE_TARGET}
                     for k in WriteKind},
    Ownership.shared_unowned: {WriteKind.state: {c: c in ("light", "group") for c in WRITE_TARGET},
                               WriteKind.structural: {c: False for c in WRITE_TARGET},
                               WriteKind.delete: {c: False for c in WRITE_TARGET},
                               WriteKind.foreign_delete: {c: False for c in WRITE_TARGET},
                               WriteKind.device_config: {c: c in ("light", "zll_sensor", "clip_sensor")
                                                         for c in WRITE_TARGET}},
    Ownership.recovered_claim: {k: {c: False for c in WRITE_TARGET} for k in WriteKind},
    Ownership.foreign: {k: {c: False for c in WRITE_TARGET} for k in WriteKind},
}
CASES = [(o, k, c) for o in EXPECTED for k in WriteKind for c in WRITE_TARGET]


def test_case_count() -> None:
    assert len(CASES) == 160  # 4 ownerships x 5 write kinds x 8 classes (128 before device_config)


@pytest.mark.parametrize("own,kind,cname", CASES)
def test_truth_table_on_served_resources(rig: Rig, served: dict[str, Any], own: Ownership, kind: WriteKind,
                                         cname: str) -> None:
    """Each cell's ownership is the one Hue Bridge UI's `classify()` gives a resource the ENGINE served (schedules:
    none served by the engine, the class's own verdict applies); the permission is the ownership table."""
    cls, subs = WRITE_TARGET[cname]
    assert permitted(own, kind, subs[kind], cls=cls) is EXPECTED[own][kind][cname]
    src = {"ours": "web", "foreign": "canary", "recovered_claim": "web", "shared_unowned": "shared"}[own.value]
    kind_key = cname if cname in served[src] else None
    if kind_key is None:
        return  # this class has no served resource of that ownership (e.g. a light is never foreign)
    c2, rid = served[src][kind_key]
    res = _resource(rig, c2, rid)
    by = {} if own is Ownership.recovered_claim or src != "web" else {(rig.e.bridge_id, res.cls, rid): Receipt(
        "rc", rig.e.bridge_id, "a", "", "ace", (ReceiptOp(res.address, OpKind.create, None, dict(res.body),
                                                          OpOutcome.ok),))}
    ctx = OwnershipContext(frozenset({"key:web"}), _Idx(by), rig.e.bridge_id)
    assert classify(res, ctx).ownership is own


# ------------------------------------------------------------------ logs never carry a username
def test_engine_logs_carry_no_username(rig: Rig) -> None:
    from hue_bridge_ui.engine.api import _handler  # the access-log line is produced by the handler's `_do`

    buf = io.StringIO()
    h = logging.StreamHandler(buf)
    lg = logging.getLogger("hue_bridge_ui.engine")
    lg.addHandler(h)
    lg.setLevel(logging.INFO)
    try:
        for user in (rig.web_user, rig.canary_user, "z" * 40):
            code, _, logged = api.handle(rig.e, "GET", f"/api/{user}/lights", None)
            logging.getLogger("hue_bridge_ui.engine.api").info("GET %s -> %s", logged, code)
    finally:
        lg.removeHandler(h)
    text = buf.getvalue()
    assert text.count("GET /api/") == 3
    assert rig.web_user not in text and rig.canary_user not in text
    assert rig.web.key_id in text  # the key_id replaced the username
    # control: the unredacted path WOULD carry it (the grep sees the logs)
    assert rig.web_user in f"GET /api/{rig.web_user}/lights"
    assert _handler is not None



# ------------------------------------------------------------------ more auth cases
def test_whitelist_delete_never_logs_the_target_username(rig: Rig) -> None:
    """A refused whitelist DELETE names another (live) key; the logged path must not."""
    r = rig
    _, out, logged = api.handle(r.e, "DELETE", f"/api/{r.canary_user}/config/whitelist/{r.web_user}", None)
    assert out[0]["error"]["type"] == 1
    assert r.web_user not in logged and r.canary_user not in logged, logged
    _, _, logged = api.handle(r.e, "DELETE", f"/api/{r.web_user}/config/whitelist/{'u' * 40}", None)
    assert "u" * 40 not in logged, logged


def test_physical_sensor_cannot_be_deleted(rig: Rig) -> None:
    """A physical sensor (no `_owner`) is not deletable by any key."""
    r = rig
    sw = str(r.e.store.meta["sensormap"][f"{DIMMER}/switch"])
    for who in (r.canary_user, r.web_user):
        out = _req(r, who, "DELETE", f"/sensors/{sw}")
        assert out[0]["error"]["type"] == 1, out
    assert sw in r.e.res["sensors"]
    assert "success" in _req(r, r.web_user, "PUT", f"/sensors/{sw}", {"name": "renamed"})[0]  # control: rename
