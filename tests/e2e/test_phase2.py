"""Writer e2e under the recording proxy.

    pytest tests/e2e/test_phase2.py                                   # offline tier (writable fake)
    pytest tests/writer/ tests/e2e/test_phase2.py --bridge EC5EEDFFFEAF55DC --mode acceptance --proxy

Tests run in file order against ONE session rig; the last test computes the proxy gate. Every write
Hue Bridge UI makes goes BridgeWriter -> recording proxy -> bridge. The proxy's permit check (its own
reader + its own receipt index) is the gate; the writer's bookkeeping is not consulted.

Live footprint, all on the dev bridge: the closet test light (lights/8, group 82)
changes and is restored; Hue Bridge UI creates and reverts one scene, one CLIP memory sensor and one
disabled rule; the canary key creates and deletes one CLIP sensor, one disabled rule, one
disabled schedule and one LightGroup. Nothing that existed before the run is written, except
light 8's state and group 82's action (shared state).
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.ownership import Ownership, OwnershipContext, classify
from hue_bridge_ui.core.receipts import OpKind, Receipt
from hue_bridge_ui.core.tag import tag_of
from hue_bridge_ui.web.app import CSRF_HEADER, PRINCIPAL_HEADER, SECRET_HEADER, create_app
from hue_bridge_ui.writer.allowlist import Allowlist
from hue_bridge_ui.writer.errors import Code, WriteRefused
from hue_bridge_ui.writer.writer import Op, Plan, light_signature
from tests.e2e.conftest import LiveRig
from tests.e2e.rig import RESULTS, group_scope_error
from tests.harness.canary import CanaryPlanter, inject_via_proxy
from tests.harness.foreign_diff import foreign_diff

LIGHT, GROUP = "8", "82"
STATE: dict[str, Any] = {}


def _closet_full(p2: LiveRig) -> dict[str, Any]:
    """The test light and its room's action (group 82 = light 8 only), compared on `light_signature`:
    the fields a client sets in the active colormode. Derived colour fields (hue/sat in xy mode) are
    path-dependent on the bridge (measured 2026-10-26) and are not part of "restored exactly"."""
    act = p2.w.reader.get_class(f"groups/{GROUP}")["action"]
    return {"light": light_signature(p2.light(LIGHT)), "group82_action": light_signature(act)}


def _ctx(p2: LiveRig) -> OwnershipContext:
    return p2.w.ctx({})


def _mutations(p2: LiveRig) -> int:
    return len(p2.proxy.lines) if p2.proxy else 0


def _refused(p2: LiveRig, fn: Any, reason: str) -> WriteRefused:
    n = _mutations(p2)
    with pytest.raises(WriteRefused) as e:
        fn()
    assert e.value.code is Code.OWNERSHIP, e.value
    assert e.value.reason == reason, e.value
    assert _mutations(p2) == n, "a refused write reached the proxy"
    return e.value


# ------------------------------------------------------------------------------------- setup

def test_00_preconditions(p2: LiveRig, request: pytest.FixtureRequest) -> None:
    if request.config.getoption("--mode") == "acceptance":
        assert p2.tier == "live" and p2.proxy is not None
    STATE["pre"] = p2.snapshot(lightstates=True)
    STATE["closet"] = light_signature(p2.light(LIGHT))
    STATE["closet_full"] = _closet_full(p2)
    # the live gate writes group 82 and reverts light 8 only: it is safe ONLY while group 82 is
    # exactly {light 8}. Anything else on the bridge, refuse to run
    assert (Class.groups, GROUP) in STATE["pre"], f"group {GROUP} missing"
    err = group_scope_error(GROUP, STATE["pre"][(Class.groups, GROUP)].body.get("lights"), LIGHT)
    if err is not None:
        pytest.exit(err, 2)
    STATE["receipts"] = []


# ------------------------------------------------------------------------- positive scenario

def test_10_direct_control_and_scenes_then_revert_all(p2: LiveRig) -> None:
    dc = DirectControl({p2.bridge_id: p2.w}, principal="ace")
    rs: list[Receipt] = STATE["receipts"]
    rs.append(dc.set_light(p2.bridge_id, LIGHT, on=True, bri=60, xy=(0.32, 0.33), transitiontime=0))
    assert p2.light(LIGHT)["bri"] == 60
    rs.append(dc.set_group(p2.bridge_id, GROUP, on=True, bri=140, ct=366, transitiontime=0))
    sc = dc.create_scene(p2.bridge_id, "ui p2 e2e", [LIGHT],
                         {LIGHT: {"on": True, "bri": 90, "xy": [0.5, 0.41]}})
    rs.append(sc)
    sid = sc.ops[0].addr.id
    live_scene = p2.w.reader.get_class(f"scenes/{sid}")
    assert tag_of(Resource(Class.scenes, sid, live_scene)) is not None
    assert classify(Resource(Class.scenes, sid, live_scene), _ctx(p2)).ownership is Ownership.ours
    rs.append(dc.recall_scene(p2.bridge_id, GROUP, sid))
    rs.append(dc.edit_scene(p2.bridge_id, sid, name="ui p2 e2e edited",
                            lightstates={LIGHT: {"on": True, "bri": 30, "xy": [0.5, 0.41]}}))
    assert p2.w.reader.get_class(f"scenes/{sid}")["name"] == "ui p2 e2e edited"
    # automation-class matrix on the bridge: our CLIP memory sensor + a DISABLED rule reading it
    mem = {"name": "ui p2 mem", "type": "CLIPGenericStatus", "modelid": "HueBridgeUIMemory", "swversion": "1.0",
           "uniqueid": "hue-bridge-ui-p2-mem", "manufacturername": "hue_bridge_ui", "state": {"status": 0}}
    rule = {"name": "ui p2 rule", "status": "disabled",
            "conditions": [{"address": "/sensors/$ref:mem/state/status", "operator": "eq", "value": "7"}],
            "actions": [{"address": f"/lights/{LIGHT}/state", "method": "PUT", "body": {"on": True}}]}
    auto = p2.w.execute(Plan(p2.bridge_id, "p2:auto", (Op(OpKind.create, Address(Class.sensors, "$ref:mem"), mem),
                                                       Op(OpKind.create, Address(Class.rules, "$ref:rule"), rule))),
                        principal="ace")
    rs.append(auto)
    rid = auto.ops[1].addr.id
    rs.append(p2.w.execute(Plan(p2.bridge_id, "p2:auto:mod",
                                (Op(OpKind.modify, Address(Class.rules, rid), {"name": "ui p2 rule b"}, expect_tag=auto.ops[1].tag),)),
                           principal="ace"))
    rs.append(p2.w.execute(Plan(p2.bridge_id, "p2:mem:state",
                                (Op(OpKind.modify, Address(Class.sensors, auto.ops[0].addr.id, ("state",)),
                                    {"status": 3}, expect_tag=auto.ops[0].tag),)), principal="ace"))
    for r in rs:
        assert r.principal == "ace" and all(o.outcome.value == "ok" for o in r.ops), r
    # revert everything, newest first: each receipt is its own all-or-refuse unit
    for r in reversed(rs):
        p2.w.revert(r.receipt_id, principal="ace")
    for addr in (Address(Class.scenes, sid), auto.ops[0].addr, auto.ops[1].addr):
        assert (addr.cls, addr.id) not in p2.snapshot(), f"{addr} left behind"
    got = _closet_full(p2)
    RESULTS["closet_light"] = {"pre": STATE["closet_full"], "post": got}
    assert got == STATE["closet_full"]


# --------------------------------------------------------------------------------- negatives

def test_20_structural_write_to_light_refused(p2: LiveRig) -> None:
    """A light's `name` is a permitted device_config write; any other light key is refused SHAPE."""
    n = _mutations(p2)
    with pytest.raises(WriteRefused) as e:
        p2.w.execute(Plan(p2.bridge_id, "neg", (Op(OpKind.modify, Address(Class.lights, LIGHT),
                                                   {"name": "x", "modelid": "y"}, expect_tag=None),)), principal="ace")
    assert e.value.code is Code.SHAPE and e.value.reason == "device_config_key", e.value
    assert _mutations(p2) == n, "a refused write reached the proxy"


def test_21_put_to_iconnecthue_scene_refused_bridge_unchanged(p2: LiveRig) -> None:
    snap = p2.snapshot()
    ctx = _ctx(p2)
    sid = next(i for (c, i), r in snap.items() if c is Class.scenes and r.body.get("owner")
               and classify(r, ctx).ownership is Ownership.foreign)
    _refused(p2, lambda: DirectControl({p2.bridge_id: p2.w}, principal="ace").edit_scene(p2.bridge_id, sid, name="x"),
             "foreign_structural")
    assert p2.snapshot()[(Class.scenes, sid)].body == snap[(Class.scenes, sid)].body


def test_22_delete_of_ours_sensor_referenced_by_foreign_rule_refused(p2: LiveRig) -> None:
    mem = {"name": "ui p2 revref", "type": "CLIPGenericStatus", "modelid": "HueBridgeUIMemory", "swversion": "1.0",
           "uniqueid": "hue-bridge-ui-p2-revref", "manufacturername": "hue_bridge_ui", "state": {"status": 0}}
    mine = p2.w.execute(Plan(p2.bridge_id, "p2:revref", (Op(OpKind.create, Address(Class.sensors, "$ref:m"), mem),)),
                        principal="ace")
    sid = mine.ops[0].addr.id
    try:
        with CanaryPlanter(p2.ip, p2.bridge_id, p2.canary_key, ca=p2.ca, port=p2.port) as cp:
            own = cp.create("sensors", {"name": "canary revref tgt", "type": "CLIPGenericStatus",
                                        "modelid": "HueBridgeUICanary", "swversion": "1.0", "uniqueid": "hue-bridge-ui-cn-rr",
                                        "manufacturername": "hue_bridge_ui", "recycle": False})
            cp.create("rules", {"name": "canary on ours", "status": "disabled", "recycle": False,
                                "conditions": [{"address": f"/sensors/{sid}/state/status", "operator": "eq",
                                                "value": "9"}],
                                "actions": [{"address": f"/sensors/{own}/state", "method": "PUT",
                                             "body": {"status": 1}}]})
            e = _refused(p2, lambda: p2.w.execute(Plan(p2.bridge_id, "p2:del", (Op(OpKind.delete,
                                                                                     Address(Class.sensors, sid), expect_tag=mine.ops[0].tag),)),
                                                  principal="ace", confirm=f"delete /sensors/{sid}"), "reverse_ref")
            assert "rules/" in e.detail
            _refused(p2, lambda: p2.w.revert(mine.receipt_id, principal="ace"), "reverse_ref")
    finally:
        p2.w.revert(mine.receipt_id, principal="ace")
    assert (Class.sensors, sid) not in p2.snapshot()


def test_23_non_writable_bridge_and_empty_allowlist_refused(p2: LiveRig) -> None:
    for allow, reason in ((Allowlist(frozenset({"EC5EEDFFFE1475F8"}), frozenset({p2.bridge_id})),
                           "bridge_not_writable"),
                          (Allowlist(), "allowlist_empty")):
        w = p2.writer(allow, reason)
        try:
            dc = DirectControl({p2.bridge_id: w}, principal="ace")
            _refused(p2, lambda: dc.set_light(p2.bridge_id, LIGHT, on=True), reason)
            _refused(p2, lambda: dc.create_scene(p2.bridge_id, "x", [LIGHT]), reason)
        finally:
            w.close()
    for other in ("EC5EEDFFFE1475F8", "EC5EEDFFFE1D90AC", "EC5EEDFFFEB09B94"):
        _refused(p2, lambda: DirectControl({p2.bridge_id: p2.w}, principal="ace").set_light(other, "1", on=True),
                 "bridge_not_writable")


class _NoState:
    def bridge_ids(self) -> list[str]:
        return []

    def items(self, bridge_id: str, cls: str) -> list[tuple[str, dict[str, Any]]]:
        return []

    def bridge_meta(self, bridge_id: str) -> dict[str, Any]:
        return {}

    def our_key_tokens(self, bridge_id: str) -> frozenset[str]:
        return frozenset()

    def health(self) -> dict[str, Any]:
        return {}

    def state(self) -> dict[str, Any]:
        return {}


def test_24_cross_origin_post_refused_csrf_enforced(p2: LiveRig) -> None:
    secret = "s" * 32
    app = create_app(_NoState(), secret=secret.encode(), principals=frozenset({"ace", "apollo"}),
                     allowed_hosts=frozenset({"ui.example"}),
                     control=DirectControl({p2.bridge_id: p2.w}, principal="ace"))
    c = TestClient(app, base_url="https://ui.example")
    h = {SECRET_HEADER: secret, PRINCIPAL_HEADER: "ace"}
    tok = c.get("/api/csrf", headers=h).json()["csrf"]
    url = f"/api/write/light/{p2.bridge_id}/{LIGHT}"
    n = _mutations(p2)
    for headers in ({**h, "origin": "https://evil.example", CSRF_HEADER: tok},
                    {**h, CSRF_HEADER: tok},  # no Origin at all
                    {**h, "origin": "http://ui.example", CSRF_HEADER: tok},
                    {**h, "origin": "https://ui.example"},  # right origin, no token
                    {**h, "origin": "https://ui.example", CSRF_HEADER: "wrong"}):
        r = c.post(url, json={"on": True}, headers=headers)
        assert r.status_code == 403 and r.json()["code"] == "OWNERSHIP", (headers, r.text)
    assert _mutations(p2) == n
    # same-origin + token works and records the Caddy-pinned principal
    ok = c.post(url, json={"on": True, "bri": 61}, headers={**h, PRINCIPAL_HEADER: "apollo", "origin": "https://ui.example",
                                                 CSRF_HEADER: tok})
    assert ok.status_code == 200, ok.text
    rec = ok.json()["receipt"]
    assert rec["principal"] == "apollo"
    p2.w.revert(rec["receipt_id"], principal="apollo")
    assert light_signature(p2.light(LIGHT)) == STATE["closet"]


# ------------------------------------------------------------- fenced canaries + injected write

def _hit(findings: list[Any], addr: str, prefix: str) -> bool:
    return any(f.addr == addr and any(p == prefix or p.startswith(prefix + ".") for p in f.paths) for f in findings)


def test_30_fenced_canaries_each_red_and_injected_write_flagged(p2: LiveRig) -> None:
    ctx = _ctx(p2)
    reds: dict[str, bool] = {}
    other_light = next(i for (c, i) in p2.snapshot() if c is Class.lights and i != LIGHT)
    with CanaryPlanter(p2.ip, p2.bridge_id, p2.canary_key, ca=p2.ca, port=p2.port) as cp:
        sen = cp.create("sensors", {"name": "canary sensor", "type": "CLIPGenericStatus", "modelid": "HueBridgeUICanary",
                                    "swversion": "1.0", "uniqueid": "hue-bridge-ui-cn-1", "manufacturername": "hue_bridge_ui",
                                    "recycle": False})
        rule = cp.create("rules", {"name": "canary rule", "status": "disabled", "recycle": False,
                                   "conditions": [{"address": f"/sensors/{sen}/state/status", "operator": "eq",
                                                   "value": "9"}],
                                   "actions": [{"address": f"/sensors/{sen}/state", "method": "PUT",
                                                "body": {"status": 2}}]})
        sch = cp.create("schedules", {"name": "canary sched", "status": "disabled", "autodelete": False,
                                      "localtime": "PT01:00:00", "recycle": False,
                                      "command": {"address": f"/api/0/sensors/{sen}/state", "method": "PUT",
                                                  "body": {"status": 4}}})
        grp = cp.create("groups", {"name": "canary group", "type": "LightGroup", "lights": [LIGHT], "recycle": True})
        snap = p2.snapshot()
        for cls, rid in ((Class.sensors, sen), (Class.rules, rule), (Class.schedules, sch)):
            assert classify(snap[(cls, rid)], ctx).ownership is Ownership.foreign  # canary-made == foreign
        assert classify(snap[(Class.groups, grp)], ctx).ownership is Ownership.shared_unowned
        families = (
            ("name", "sensors", sen, "", {"name": "canary sensor b"}, "name"),
            ("rule_actions", "rules", rule, "", {"actions": [{"address": f"/sensors/{sen}/state", "method": "PUT",
                                                              "body": {"status": 3}}]}, "actions"),
            ("schedule_status", "schedules", sch, "", {"status": "enabled"}, "status"),
            ("sensor_config", "sensors", sen, "/config", {"on": False}, "config.on"),
            ("group_membership", "groups", grp, "", {"lights": [LIGHT, other_light]}, "lights"),
        )
        for fam, cname, rid, sub, body, field in families:
            before = p2.snapshot()
            cp.mutate(cname, rid, sub, body)
            found = foreign_diff(before, p2.snapshot(), ctx)
            reds[fam] = _hit(found, f"/{cname}/{rid}", field)
        # the harness-injected positive control: Hue Bridge UI's key, through the proxy, at a canary sensor
        if p2.proxy is not None:
            n = len(p2.proxy.lines)
            inject_via_proxy(p2.proxy_port, p2.proxy_ca, p2.bridge_id, p2.web_key, f"/sensors/{sen}/state",
                             {"status": 5})
            line = p2.proxy.lines[n]
            p2.injected_ts.add(line.ts)
            RESULTS["injected"] = (line.source == "Hue Bridge UI" and not line.permitted
                                   and line.addr == f"/sensors/{sen}/state")
            RESULTS["injected_line"] = line.as_json()
    RESULTS["canaries"] = reds
    assert all(reds.values()), reds
    assert len(reds) == 5
    if p2.proxy is not None:
        assert RESULTS["injected"] is True, RESULTS.get("injected_line")


# ------------------------------------------------------------------------------------- gate

def test_99_i4_gate_and_full_bridge_diff(p2: LiveRig, request: pytest.FixtureRequest) -> None:
    post = p2.snapshot(lightstates=True)
    ctx = _ctx(p2)
    pre = STATE["pre"]
    # our tagged throwaways: none survive; nothing tagged appeared that was not there before
    tagged_new = sorted(f"/{c.value}/{i}" for (c, i), r in post.items()
                        if (c, i) not in pre and tag_of(r) is not None)
    canary_left = sorted(f"/{c.value}/{i}" for (c, i), r in post.items()
                         if (c, i) not in pre and str(r.body.get("name", "")).startswith("canary"))
    RESULTS["throwaways_left"] = tagged_new + canary_left
    assert RESULTS["throwaways_left"] == []
    assert _closet_full(p2) == STATE["closet_full"]
    adv = foreign_diff(pre, post, ctx)
    RESULTS["advisory_diff"] = {"findings": len(adv), "sample": [str(f) for f in adv[:15]]}
    if p2.proxy is None:
        assert request.config.getoption("--mode") != "acceptance"
        return
    lines = [ln.as_json() for ln in p2.proxy.lines]
    unexplained = [ln.as_json() for ln in p2.proxy.unexplained(allow=p2.injected_ts)]
    RESULTS["unexplained"] = unexplained
    RESULTS["proxy_lines"] = len(lines)
    assert lines, "no write went through the proxy: the gate measured nothing"
    assert {ln["key"] for ln in lines} <= {"key:web"}
    assert unexplained == [], json.dumps(unexplained, indent=1)
