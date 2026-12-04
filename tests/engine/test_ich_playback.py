"""iConnectHue switch authoring and playback against the engine (Hue migration).

The app is not run here: the bodies are the ones iConnectHue itself wrote on the four household bridges
(`tests/fixtures/house-a/*/v1_full.json`, every resourcelink with the app's bundle classid), replayed
in the app's order (discovery probe, link, full read, memory sensors, scenes, rules, bundle) with the household
ids remapped onto the bench (dimmer -> the engine's RWL022 switch sensor, every group -> 82, every light -> 8).
Read-only fields (owner, created, lasttriggered, timestriggered, lastupdated, locked, version) are dropped, as
the app cannot send them. Then: short press and hold on the dimmer drive two distinguishable lamp actions; edit,
engine restart, reopen and press again; delete; the unrelated lamp never sees a frame.

The physical leg (real app save, real press, observed lamp) stays pending on the spare rig.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from hue_bridge_ui.core.adopt import ICH_BUNDLE_CLASSID, IMPORT_OWNER_LABELS_DEFAULT
from hue_bridge_ui.engine import api
from tests.engine.conftest import ENGINE_ID, Rig, make_rig
from tests.engine.fake_z2m import DIMMER, LIGHT8

BASELINE = Path(__file__).resolve().parents[1] / "fixtures" / "house-a"
APP = sorted(IMPORT_OWNER_LABELS_DEFAULT)[0]
UNRELATED = "0x0017880108aaaa01"  # the bench's second lamp: no cluster names it
_RO = frozenset({"owner", "created", "lasttriggered", "timestriggered", "lastupdated", "locked", "version", "lights"})


def _clusters() -> list[tuple[str, str, dict[str, Any]]]:
    out = []
    for f in sorted(BASELINE.glob("*/v1_full.json")):
        d = json.loads(f.read_text())
        out += [(f.parent.name, bid, d) for bid, rl in sorted(d["resourcelinks"].items())
                if rl.get("classid") == ICH_BUNDLE_CLASSID]
    return out


CLUSTERS = _clusters()


def _strip(o: dict[str, Any]) -> dict[str, Any]:
    o = {k: v for k, v in o.items() if k not in _RO}
    if isinstance(o.get("state"), dict):
        o["state"] = {k: v for k, v in o["state"].items() if k != "lastupdated"}
    return o


def _link_app(r: Rig) -> str:
    """Discovery probe with no key, then the link button, as an app does it."""
    pub = api.handle(r.e, "GET", "/api/config", None)[1]
    assert pub["bridgeid"] == r.e.bridge_id, pub
    _, out, _ = api.handle(r.e, "POST", "/api", {"devicetype": APP})
    assert out[0]["error"]["type"] == 101, "no key before the link button"
    r.e.open_link(30)
    _, out, _ = api.handle(r.e, "POST", "/api", {"devicetype": APP})
    return str(out[0]["success"]["username"])


def _req(r: Rig, user: str, method: str, path: str, body: Any = None) -> Any:
    out = api.handle(r.e, method, f"/api/{user}{path}", body)[1]
    r.settle()
    return out


def _ok(out: Any) -> str:
    assert isinstance(out, list) and "success" in out[0], out
    return str(out[0]["success"].get("id", ""))


def _switch_sid(r: Rig) -> str:
    return str(r.e.store.meta["sensormap"][f"{DIMMER}/switch"])


def _sets(r: Rig, ieee: str) -> list[Any]:
    return [b for d, t, b in r.zb.frames if d == "in" and t == f"zigbee2mqtt/{ieee}/set"]


# ------------------------------------------------------------------ discovery
@pytest.mark.parametrize("path", ["/api/config", "/api/nouser/config", "/api/" + "0" * 40 + "/config"])
def test_discovery_probe_reads_identity_without_a_key(rig: Rig, path: str) -> None:
    code, out, logged = api.handle(rig.e, "GET", path, None)
    assert code == 200 and out["bridgeid"] == ENGINE_ID and out["apiversion"] and out["factorynew"] is False
    assert "whitelist" not in out and "localtime" not in out, "the public subset carries identity only"
    assert "0" * 40 not in logged


def test_discovery_probe_mac_only_when_the_bridgeid_carries_one() -> None:
    def pub(bid: str) -> dict[str, Any]:
        return api._public_config(SimpleNamespace(bridge_id=bid, cfg=SimpleNamespace(name="n")))  # type: ignore[arg-type]
    assert pub("EC5EEDFFFEAF55DC")["mac"] == "ec:5e:ed:af:55:dc"
    assert "mac" not in pub(ENGINE_ID)


def test_unknown_key_still_refused_off_the_probe(rig: Rig) -> None:
    for m, p in (("GET", "/api/nouser/lights"), ("GET", "/api/nouser"), ("PUT", "/api/nouser/config")):
        out = api.handle(rig.e, m, p, {"name": "x"} if m == "PUT" else None)[1]
        assert out[0]["error"]["type"] == 1, (m, p, out)


# ------------------------------------------------------------------ authoring
def _replay(r: Rig, user: str, d: dict[str, Any], bid: str) -> dict[str, str]:
    """Write one cluster in the app's order; return household address -> engine address."""
    rl = d["resourcelinks"][bid]
    links = [tuple(x.strip("/").split("/")) for x in rl["links"]]
    m: dict[str, str] = {}
    for cls, i in links:
        if cls == "sensors":
            s = d["sensors"][i]
            m[f"/sensors/{i}"] = (f"/sensors/{_switch_sid(r)}" if s["type"].startswith("ZLL") else
                                  f"/sensors/{_ok(_req(r, user, 'POST', '/sensors', _strip(s)))}")
    for cls, i in links:
        if cls == "scenes":
            m[f"/scenes/{i}"] = f"/scenes/{_ok(_req(r, user, 'POST', '/scenes', {**_strip(d['scenes'][i]), 'group': '82'}))}"

    def remap(o: Any) -> Any:
        t = json.dumps(o)
        for a, b in m.items():
            t = t.replace(f'"{a}/', f'"{b}/').replace(f'"{a}"', f'"{b}"')
            if a.startswith("/scenes/"):
                t = t.replace(f'"scene": "{a[8:]}"', f'"scene": "{b[8:]}"')
        t = re.sub(r'"/groups/\d+/', '"/groups/82/', t)
        return json.loads(re.sub(r'"/lights/\d+/', '"/lights/8/', t))

    for cls, i in links:
        if cls == "rules":
            body = remap(_strip(d["rules"][i]))
            m[f"/rules/{i}"] = rid = f"/rules/{_ok(_req(r, user, 'POST', '/rules', body))}"
            back = _req(r, user, "GET", rid)
            for k in ("name", "conditions", "actions", "status"):
                assert back[k] == body[k], (rid, k, back[k], body[k])
    bundle = {**_strip(rl), "links": [m[x] for x in rl["links"]]}
    m[f"/resourcelinks/{bid}"] = rlid = f"/resourcelinks/{_ok(_req(r, user, 'POST', '/resourcelinks', bundle))}"
    back = _req(r, user, "GET", rlid)
    assert {k: back[k] for k in ("classid", "description", "links", "name")} == \
        {k: bundle[k] for k in ("classid", "description", "links", "name")}
    return m


@pytest.mark.parametrize("bridge,bid,d", CLUSTERS, ids=[f"{b}-{i}" for b, i, _ in CLUSTERS])
def test_every_household_cluster_writes_reads_back_and_deletes(tmp_path: Path, bridge: str, bid: str,
                                                                d: dict[str, Any]) -> None:
    r = make_rig(tmp_path / "e")
    try:
        user = _link_app(r)
        m = _replay(r, user, d, bid)
        full = _req(r, user, "GET", "")
        mine = [a for a in m.values() if not a.startswith(f"/sensors/{_switch_sid(r)}")]
        for a in mine:
            _, cls, i = a.split("/")
            assert i in full[cls], a
        for a in sorted(set(mine), key=lambda a: ["resourcelinks", "rules", "scenes", "sensors"].index(a.split("/")[1])):
            out = _req(r, user, "DELETE", a)
            assert "success" in out[0], (a, out)
        full = _req(r, user, "GET", "")
        assert not full["rules"] and not full["resourcelinks"] and not full["scenes"]
        assert set(full["sensors"]) == set(_req(r, r.web_user, "GET", "/sensors")), "only physical sensors left"
    finally:
        r.e.store.close()


def test_cluster_count_is_the_household() -> None:
    assert len(CLUSTERS) == 19, [f"{b}/{i}" for b, i, _ in CLUSTERS]


_BTN = {1: "on", 2: "up", 3: "down", 4: "off"}
_GEST = {0: "press", 1: "hold", 2: "press_release", 3: "hold_release"}
DIMMER_CLUSTERS = [c for c in CLUSTERS if all(
    c[2]["sensors"][x.split("/")[-1]].get("modelid") != "RDM002"  # tap dials: bench has none
    for x in c[2]["resourcelinks"][c[1]]["links"] if x.startswith("/sensors/"))]


@pytest.mark.parametrize("bridge,bid,d", DIMMER_CLUSTERS, ids=[f"{b}-{i}" for b, i, _ in DIMMER_CLUSTERS])
def test_every_household_dimmer_cluster_plays_back(tmp_path: Path, bridge: str, bid: str, d: dict[str, Any]) -> None:
    """Each button event a replayed cluster listens for fires a rule iff the app left one enabled for it."""
    r = make_rig(tmp_path / "e")
    try:
        user = _link_app(r)
        m = _replay(r, user, d, bid)
        rules = {a.split("/")[-1]: _req(r, user, "GET", a) for k, a in m.items() if k.startswith("/rules/")}
        listens: dict[int, bool] = {}
        for body in rules.values():
            for c in body["conditions"]:
                if c["address"].endswith("/state/buttonevent"):
                    ev = int(c["value"])
                    listens[ev] = listens.get(ev, False) or body["status"] == "enabled"
        assert listens, "a dimmer cluster with no button rule"
        for ev, enabled in sorted(listens.items()):
            before = {rid: _req(r, user, "GET", f"/rules/{rid}")["timestriggered"] for rid in rules}
            b, g = divmod(ev, 1000)
            if g == 2:
                r.zb.press(DIMMER, f"{_BTN[b]}_press")
            r.zb.press(DIMMER, f"{_BTN[b]}_{_GEST[g]}")
            r.settle(1)
            fired = [rid for rid in rules if _req(r, user, "GET", f"/rules/{rid}")["timestriggered"] > before[rid]]
            assert bool(fired) == enabled, (ev, enabled, fired)
            r.settle(6)  # past the clusters' 5 s ddx/stable windows before the next button
        assert _sets(r, UNRELATED) == []
    finally:
        r.e.store.close()


# ------------------------------------------------------------------ playback
def _template(kind: str) -> dict[str, Any]:
    """The app's own button-rule shape (first cluster rule: buttonevent eq + lastupdated dx)."""
    _, bid, d = CLUSTERS[0]
    for x in d["resourcelinks"][bid]["links"]:
        if x.startswith("/rules/"):
            rule = _strip(d["rules"][x.split("/")[-1]])
            ops = [c["operator"] for c in rule["conditions"]]
            if ops[:2] == ["eq", "dx"]:
                return rule
    raise AssertionError(f"no {kind} template")


def _button_rule(sid: str, event: int, light_body: dict[str, Any]) -> dict[str, Any]:
    t = _template("button")
    return {**t, "name": f"bench {event}", "status": "enabled", "conditions": [
        {"address": f"/sensors/{sid}/state/buttonevent", "operator": "eq", "value": str(event)},
        {"address": f"/sensors/{sid}/state/lastupdated", "operator": "dx"}],
        "actions": [{"address": "/lights/8/state", "method": "PUT", "body": light_body}]}


SHORT = {"on": True, "bri": 254, "ct": 233}
HOLD = {"on": True, "bri": 40, "xy": [0.675, 0.322]}


def test_short_and_hold_drive_two_lamp_actions_through_edit_restart_and_delete(tmp_path: Path) -> None:
    sd = tmp_path / "e"
    r = make_rig(sd)
    user = _link_app(r)
    sid = _switch_sid(r)
    short = _ok(_req(r, user, "POST", "/rules", _button_rule(sid, 1002, SHORT)))
    hold = _ok(_req(r, user, "POST", "/rules", _button_rule(sid, 1001, HOLD)))
    bundle = _ok(_req(r, user, "POST", "/resourcelinks", {
        "name": "bench dimmer", "description": "bench", "type": "Link", "classid": ICH_BUNDLE_CLASSID,
        "recycle": False, "links": [f"/sensors/{sid}", f"/rules/{short}", f"/rules/{hold}"]}))

    r.zb.press(DIMMER, "on_press")
    r.zb.press(DIMMER, "on_press_release")
    r.settle(1)
    s1 = _sets(r, LIGHT8)
    assert s1 and s1[-1].get("brightness") == 254 and "color_temp" in s1[-1], s1
    r.zb.press(DIMMER, "on_press")
    r.zb.press(DIMMER, "on_hold")
    r.settle(1)
    s2 = _sets(r, LIGHT8)[len(s1):]
    assert s2 and s2[-1].get("brightness") == 40 and "color" in s2[-1], s2
    assert _req(r, user, "GET", "/lights/8")["state"]["bri"] == 40

    # edit in the app: the short press now dims to 128
    out = _req(r, user, "PUT", f"/rules/{short}", {"actions": [
        {"address": "/lights/8/state", "method": "PUT", "body": {"on": True, "bri": 128}}]})
    assert "success" in out[0], out
    r.e.store.close()

    # engine restart, the app reopens (full read) and the user presses again
    r = make_rig(sd)
    full = _req(r, user, "GET", "")
    assert full["rules"][short]["actions"][0]["body"] == {"on": True, "bri": 128}
    assert full["rules"][hold]["actions"][0]["body"] == HOLD
    assert full["resourcelinks"][bundle]["links"][1:] == [f"/rules/{short}", f"/rules/{hold}"]
    n = len(_sets(r, LIGHT8))
    r.zb.press(DIMMER, "on_press")
    r.zb.press(DIMMER, "on_press_release")
    r.settle(1)
    s3 = _sets(r, LIGHT8)[n:]
    assert s3 and s3[-1].get("brightness") == 128, s3

    # delete in the app: a press does nothing afterwards
    for a in (f"/resourcelinks/{bundle}", f"/rules/{short}", f"/rules/{hold}"):
        assert "success" in _req(r, user, "DELETE", a)[0]
    n = len(_sets(r, LIGHT8))
    r.zb.press(DIMMER, "on_press")
    r.zb.press(DIMMER, "on_press_release")
    r.settle(1)
    assert _sets(r, LIGHT8)[n:] == []
    assert _sets(r, UNRELATED) == [], "the unrelated lamp never got a frame"
    r.e.store.close()
