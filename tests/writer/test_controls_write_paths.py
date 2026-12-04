"""The controls' write paths through `DirectControl` on the writable fake bridge, the UI
surface over a live runtime (write routes present only with HUE_BRIDGE_UI_WRITABLE_BRIDGES), the SSE fold of
colour, and the browser event fan-out.

Each regression test names the live failure it reproduces (seen on a bridge, 2026-10-27).
"""

from __future__ import annotations

import asyncio
import html
import json
import secrets
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi.testclient import TestClient

from hue_bridge_ui.bridge.cache import ResourceCache
from hue_bridge_ui.config import load
from hue_bridge_ui.control import DirectControl
from hue_bridge_ui.core.address import Class, Resource
from hue_bridge_ui.core.receipts import OpOutcome
from hue_bridge_ui.core.tag import tag_of
from hue_bridge_ui.runtime import Runtime, build_app
from hue_bridge_ui.web.events import Broadcaster, light_frame
from hue_bridge_ui.web.model import Light, scene_drafts
from hue_bridge_ui.writer.writer import readback_mismatch
from tests.writer.conftest import WRig
from tests._fixtures import HOUSE_ENV

B = "EC5EEDFFFEAF55DC"
LIGHT = "8"


def dc(r: WRig) -> DirectControl:
    return DirectControl({B: r.w}, principal="ace")


# ---------------------------------------------------------------- writer readback (live regression)

def test_scene_edit_with_transitiontime_is_ok_not_lost_race(wrig: WRig) -> None:
    """Live gate: the scene editor saves lightstates with `transitiontime`; the bridge stores the
    scene without it, so readback called every edit `lost_race` and the receipt was not revertible."""
    c = dc(wrig)
    made = c.create_scene(B, "p2c tt", [LIGHT], {LIGHT: {"on": True, "bri": 254, "xy": [0.6665, 0.3282],
                                                        "transitiontime": 4}})
    assert made.ops[0].outcome is OpOutcome.ok
    sid = made.ops[0].addr.id
    ed = c.edit_scene(B, sid, name="p2c tt edited",
                      lightstates={LIGHT: {"on": True, "bri": 60, "xy": [0.6665, 0.3282], "transitiontime": 4}})
    assert ed.ops[0].outcome is OpOutcome.ok, ed.ops[0]
    c.revert(B, ed.receipt_id)
    assert wrig.fb.dump["scenes"][sid]["name"] == "p2c tt"
    c.revert(B, made.receipt_id)
    assert sid not in wrig.fb.dump["scenes"]


def test_readback_ignores_lightstate_transitiontime_only() -> None:
    node = {"lightstates": {"8": {"on": True, "bri": 60}}}
    assert readback_mismatch(node, {"lightstates": {"8": {"on": True, "bri": 60, "transitiontime": 4}}}) == []
    assert readback_mismatch(node, {"lightstates": {"8": {"on": True, "bri": 61, "transitiontime": 4}}}) == \
        ["lightstates.8"]


# ---------------------------------------------------------------- duplicate (ours only)

def test_duplicate_ours_copies_lights_and_lightstates(wrig: WRig) -> None:
    c = dc(wrig)
    made = c.create_scene(B, "p2c dup src", [LIGHT], {LIGHT: {"on": True, "bri": 90, "ct": 300}})
    sid = made.ops[0].addr.id
    dup = c.duplicate_scene(B, sid)
    nid = dup.ops[0].addr.id
    assert nid != sid and dup.ops[0].outcome is OpOutcome.ok
    body = wrig.fb.dump["scenes"][nid]
    assert body["name"] == "p2c dup src copy" and body["lights"] == [LIGHT]
    assert wrig.fb.lightstates[nid][LIGHT] == {"on": True, "bri": 90, "ct": 300}
    assert tag_of(Resource(Class.scenes, nid, body)) is not None
    c.revert(B, dup.receipt_id)
    c.revert(B, made.receipt_id)
    assert nid not in wrig.fb.dump["scenes"] and sid not in wrig.fb.dump["scenes"]


def test_duplicate_foreign_scene_as_mine_only_reads_the_source(wrig: WRig) -> None:
    """A foreign scene duplicates into a new scene of ours; the only write is the create."""
    sid = next(i for i, s in wrig.fb.dump["scenes"].items() if s.get("group") == "82")
    wrig.fb.lightstates[sid] = {lid: {"on": True, "bri": 50} for lid in wrig.fb.dump["scenes"][sid]["lights"]}
    before = json.dumps(wrig.fb.dump["scenes"][sid], sort_keys=True)
    n = len(wrig.fb.writes)
    dup = dc(wrig).duplicate_scene(B, sid)
    assert [(m, p) for m, p, _, _ in wrig.fb.writes[n:]] == [("POST", "/scenes")]
    nid = dup.ops[0].addr.id
    assert tag_of(Resource(Class.scenes, nid, wrig.fb.dump["scenes"][nid])) is not None
    assert json.dumps(wrig.fb.dump["scenes"][sid], sort_keys=True) == before
    dc(wrig).revert(B, dup.receipt_id)


def test_owns_and_writable(wrig: WRig) -> None:
    c = dc(wrig)
    assert c.writable() == frozenset({B})
    made = c.create_scene(B, "p2c own", [LIGHT])
    sid = made.ops[0].addr.id
    # ownership is judged on the TOKENISED body, as the reader returns it (the raw dump carries a raw key)
    body = wrig.w.reader.get_class(f"scenes/{sid}")
    assert c.owns(B, Class.scenes, sid, body)
    foreign = next(i for i, s in wrig.fb.dump["scenes"].items() if s.get("group") == "82")
    assert not c.owns(B, Class.scenes, foreign, wrig.w.reader.get_class(f"scenes/{foreign}"))
    assert not c.owns("EC5EEDFFFE1475F8", Class.scenes, sid, body)
    c.revert(B, made.receipt_id)


def test_writes_on_one_bridge_are_serialised(wrig: WRig) -> None:
    """The web layer runs writes on a thread pool; one BridgeWriter (one journal) takes one plan at a time."""
    c = dc(wrig)
    active, peak = [0], [0]
    real = wrig.w.execute

    def spy(*a: Any, **k: Any) -> Any:
        active[0] += 1
        peak[0] = max(peak[0], active[0])
        try:
            time.sleep(0.05)
            return real(*a, **k)
        finally:
            active[0] -= 1
    wrig.w.execute = spy  # type: ignore[method-assign]
    ts = [threading.Thread(target=c.as_principal("ace").set_light, args=(B, LIGHT), kwargs={"on": True, "bri": 10 + i})
          for i in range(4)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    assert peak[0] == 1


# ---------------------------------------------------------------- SSE colour fold + fan-out

def _cache(tmp_path: Path) -> ResourceCache:
    c = ResourceCache(tmp_path / "c.db")
    c.rebuild(B, {"lights": {LIGHT: {"name": "x", "state": {"on": False, "bri": 254, "xy": [0.448, 0.4047], "ct": 350,
                                                          "colormode": "xy"}}}}, classes=("lights",))
    return c


def test_sse_folds_xy_colour(tmp_path: Path) -> None:
    c = _cache(tmp_path)
    ev = {"type": "update", "id": "e1", "creationtime": "2026-10-27T18:00:00Z",
          "data": [{"type": "light", "id_v1": f"/lights/{LIGHT}", "on": {"on": True},
                    "color": {"xy": {"x": 0.1391, "y": 0.109}},
                    "color_temperature": {"mirek": None, "mirek_valid": False}}]}
    assert c.apply_event(B, ev) == 1
    st = c.get(B, "lights", LIGHT)["state"]  # type: ignore[index]
    assert st["on"] is True and st["xy"] == [0.1391, 0.109] and st["colormode"] == "xy"


def test_sse_folds_ct_and_switches_mode(tmp_path: Path) -> None:
    c = _cache(tmp_path)
    ev = {"type": "update", "data": [{"type": "light", "id_v1": f"/lights/{LIGHT}",
                                      "color": {"xy": {"x": 0.45, "y": 0.41}},
                                      "color_temperature": {"mirek": 366, "mirek_valid": True}}]}
    c.apply_event(B, ev)
    st = c.get(B, "lights", LIGHT)["state"]  # type: ignore[index]
    assert st["ct"] == 366 and st["colormode"] == "ct"


def test_broadcaster_frames_from_cache_and_drops_on_full() -> None:
    bc = Broadcaster(maxsize=1)
    q = bc.subscribe()
    f = light_frame(B, LIGHT, {"state": {"on": True, "bri": 89, "colormode": "ct", "ct": 366},
                               "_hue_bridge_ui": {"via": "sse", "event_id": "e9"}})
    assert f["k"] == f"{B}/{LIGHT}" and f["on"] is True and f["bri"] == 89 and f["ev"] == "e9" and len(f["rgb"]) == 6
    bc.publish([f])
    bc.publish([f])  # full: dropped, never blocks the SSE thread
    assert q.qsize() == 1

    async def drive() -> list[str]:
        it = bc.stream(q, keepalive_s=0.01)
        got = [await it.__anext__(), await it.__anext__(), await it.__anext__()]  # hello, frame, keepalive
        bc.close()
        got += [x async for x in it]
        return got

    got = asyncio.run(drive())
    assert got[0].startswith(":")
    msg = got[1]
    assert msg.startswith("event: lights\ndata: ") and json.loads(msg.split("data: ", 1)[1])[0]["k"] == f"{B}/{LIGHT}"
    assert got[2] == ": ka\n\n" and got[3:] == []
    assert bc.subscribers == 0


def test_runtime_on_event_publishes_cache_state(tmp_path: Path) -> None:
    secret = tmp_path / "s"
    secret.write_text("x" * 32)
    with Runtime(load({**HOUSE_ENV, "HUE_BRIDGE_UI_BRIDGES": f"{B}@127.0.0.1", "HUE_BRIDGE_UI_SECRET_FILE": str(secret),
                       "HUE_BRIDGE_UI_DB": str(tmp_path / "d.db")})) as rt:
        rt.cache.rebuild(B, {"lights": {LIGHT: {"state": {"on": False, "bri": 254, "colormode": "xy",
                                                          "xy": [0.448, 0.4047]}}}}, classes=("lights",))
        q = rt.events.subscribe()
        rt.on_event(B, {"type": "update", "id": "ev-1", "data": [{"type": "light", "id_v1": f"/lights/{LIGHT}",
                                                                  "on": {"on": True}, "dimming": {"brightness": 50.0}}]})
        frames = json.loads(str(q.get_nowait()).split("data: ", 1)[1])
        assert frames == [light_frame(B, LIGHT, rt.cache.get(B, "lights", LIGHT) or {})]
    assert frames[0]["on"] is True and frames[0]["ev"] == "ev-1" and frames[0]["bri"] == 127  # bri_from_pct(50.0)


# ---------------------------------------------------------------- scene drafts (palette / gradient)

def _L(i: int, plug: bool = False) -> Light:  # noqa: N802 - a stand-in carrying only `draft`
    return cast(Light, _Stub(i, plug))


class _Stub:
    def __init__(self, i: int, plug: bool = False) -> None:
        self.draft = {"id": str(i), "name": f"l{i}", "on": False, "bri": 200, "plug": plug, "ct": 366, "xy": [0.45, 0.41],
                      "mode": "ct", "col": not plug, "ctc": not plug, "ctmin": 153, "ctmax": 500}


def test_palette_deals_round_robin_and_skips_plugs() -> None:
    ls = [_L(1), _L(2), _L(3), _L(4), _L(5, plug=True)]
    drafts, picked = scene_drafts(ls, "palette")
    assert picked == ["Ember", "Gold", "Rose"]
    assert [d["mode"] for d in drafts[:4]] == ["xy"] * 4
    assert drafts[0]["xy"] == drafts[3]["xy"] != drafts[1]["xy"]
    assert drafts[4]["on"] is False and drafts[4]["desc"] == "off"


def test_gradient_samples_first_and_last_stop() -> None:
    drafts, picked = scene_drafts([_L(1), _L(2), _L(3)], "gradient")
    assert picked == ["Gold", "Rose", "Violet"]
    assert drafts[0]["xy"] != drafts[2]["xy"] and all(d["on"] for d in drafts)


def test_current_uses_stored_lightstates_when_read() -> None:
    drafts, _ = scene_drafts([_L(1)], "current", {"1": {"on": True, "bri": 30, "xy": [0.2, 0.3]}})
    assert drafts[0]["on"] is True and drafts[0]["bri"] == 30 and drafts[0]["xy"] == [0.2, 0.3]


# ---------------------------------------------------------------- the app over a writable fake bridge

@pytest.fixture
def live_app(wrig: WRig, tmp_path: Path) -> Iterator[tuple[TestClient, str, Runtime]]:
    """The production wiring (Runtime.open_writers -> build_app) over the writable fake, served
    in-process; every request goes through the real frontdoor (secret, principal, Host, Origin, CSRF)."""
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
        yield c, secret, rt
    finally:
        c.close()
        rt.close()  # its writers, clients, pin store and cache
        wrig.w = wrig.writer(store="after")


def test_write_routes_absent_when_writes_are_off(tmp_path: Path, wrig: WRig) -> None:
    """`HUE_BRIDGE_UI_WRITABLE_BRIDGES=none` is the off switch (unset means every configured bridge)."""
    secret = tmp_path / "s"
    secret.write_text("y" * 32)
    rt = Runtime(load({**HOUSE_ENV, "HUE_BRIDGE_UI_BRIDGES": f"{B}@127.0.0.1:{wrig.port}", f"HUE_BRIDGE_UI_KEYFILE_{B}": str(wrig.keyfile),
                       "HUE_BRIDGE_UI_WRITABLE_BRIDGES": "none",
                       "HUE_BRIDGE_UI_CA": str(wrig.pki.ca), "HUE_BRIDGE_UI_SECRET_FILE": str(secret),
                       "HUE_BRIDGE_UI_DB": str(tmp_path / "d.db"), "HUE_BRIDGE_UI_SSE": "0"}))
    rt.open_writers()
    assert rt.writers == {} and rt.control() is None
    app = build_app(rt)
    rt.close()
    # the generic editor's compile/preview POST writes nothing; every other route is GET-only
    methods = {m for r in app.routes for m in (getattr(r, "methods", None) or ())
               if not (m == "POST" and getattr(r, "path", "") == "/automations/{bridge}/source")}
    assert methods <= {"GET", "HEAD"}


def test_ui_controls_target_the_writable_bridge_and_post_works(live_app: tuple[TestClient, str, Runtime],
                                                               wrig: WRig) -> None:
    c, _, rt = live_app
    html = c.get("/room/middle/82").text
    assert 'data-act="toggle" data-k="group" data-b="EC5EEDFFFEAF55DC" data-id="82" aria-pressed' in html
    assert 'data-ro="1"' not in html.split('class="hero"', 1)[1].split("</div></div>", 1)[0]
    assert 'data-csrf-url="/api/csrf"' in html and "writes: middle" in html
    url = f"/api/write/light/{B}/{LIGHT}"
    r = c.post(url, json={"on": True, "bri": 77})
    assert r.status_code == 200, r.text
    assert wrig.fb.dump["lights"][LIGHT]["state"]["bri"] == 77
    url = f"/api/write/revert/{B}/{r.json()['receipt']['receipt_id']}"
    assert c.post(url).status_code == 200


def test_scene_create_then_edit_page_shows_ours_and_refresh(live_app: tuple[TestClient, str, Runtime],
                                                             wrig: WRig) -> None:
    c, _, rt = live_app
    url = f"/api/write/scene/{B}"
    r = c.post(url, json={"name": "p2c ui", "lights": [LIGHT],
                          "lightstates": {LIGHT: {"on": True, "bri": 120, "ct": 300}}})
    assert r.status_code == 200, r.text
    sid = r.json()["receipt"]["ops"][0]["addr"].split("/")[2]
    page = c.get(f"/scenes/middle/{sid}/edit").text  # refresh() re-read the bridge: the scene is there
    assert "made here" in page and 'data-act="dup"' in page and 'name="name"' in page
    assert "as the scene stores them" in page
    room = c.get("/room/middle/82").text
    assert f'data-s="{sid}"' in room  # a Hue Bridge UI LightScene is homed on the room holding its lights
    foreign = next(i for i, s in wrig.fb.dump["scenes"].items() if s.get("group") == "82" and i != sid)
    fp = c.get(f"/scenes/middle/{foreign}/edit").text
    assert "another app" in fp and "Duplicate as mine" in fp and 'name="name"' not in fp
    url = f"/api/write/revert/{B}/{r.json()['receipt']['receipt_id']}"
    assert c.post(url).status_code == 200


def test_used_by_lists_rules_recalling_the_scene(live_app: tuple[TestClient, str, Runtime], wrig: WRig) -> None:
    c, _, rt = live_app
    target = None
    for rule in wrig.fb.dump["rules"].values():
        for a in rule.get("actions") or []:
            if isinstance(a.get("body"), dict) and "scene" in a["body"] and str(a["body"]["scene"]) in wrig.fb.dump["scenes"]:
                target = (rule["name"], str(a["body"]["scene"]))
                break
        if target:
            break
    assert target, "fixture has a rule that recalls a scene"
    page = c.get(f"/scenes/middle/{target[1]}/edit")
    assert page.status_code == 200
    assert "Used by" in page.text and html.escape(target[0], quote=True) in page.text


# ---------------------------------------------------------------- device_config routes

_DEVICE_CONFIG_ROUTES: list[tuple[str, dict[str, Any]]] = [
    (f"light/{B}/{LIGHT}/name", {"name": "Test route"}),
    (f"light/{B}/{LIGHT}/startup", {"mode": "safety"}),
    (f"motion/{B}/3", {"sensitivity": 3, "ledindication": True}),
    (f"lightlevel/{B}/4", {"tholddark": 9000}),
    (f"wall/{B}/18", {"devicemode": "dualrocker"}),
    (f"sensor/{B}/3/name", {"name": "Test hall"}),
]


def _devices(r: WRig) -> str:
    return json.dumps({k: r.fb.dump[k] for k in ("lights", "sensors")}, sort_keys=True)


@pytest.mark.parametrize("path,body", _DEVICE_CONFIG_ROUTES, ids=[p for p, _ in _DEVICE_CONFIG_ROUTES])
def test_device_config_route_receipt_pre_image_and_revert(live_app: tuple[TestClient, str, Runtime], wrig: WRig,
                                                     path: str, body: dict[str, Any]) -> None:
    """Every device_config route returns a receipt whose op carries a non-empty pre-image; its revert
    puts the bridge back byte-equal on lights and sensors."""
    c, _, _ = live_app
    before = _devices(wrig)
    url = f"/api/write/config/{path}"
    r = c.post(url, json=body)
    assert r.status_code == 200, r.text
    (op,) = r.json()["receipt"]["ops"]
    assert op["kind"] == "modify" and op["outcome"] == "ok" and op["pre_image"], op
    assert _devices(wrig) != before
    url = f"/api/write/revert/{B}/{r.json()['receipt']['receipt_id']}"
    assert c.post(url).status_code == 200
    assert _devices(wrig) == before


def test_device_config_routes_refuse_foreign_unwritable_and_bad_bodies(live_app: tuple[TestClient, str, Runtime],
                                                                   wrig: WRig) -> None:
    """Daylight / a foreign CLIP sensor -> 403 OWNERSHIP; a light route on a bridge with no writer -> 403
    bridge_not_writable; an unknown body key -> 400; the write guard covers the new routes. Nothing sent."""
    c, _, _ = live_app
    s = wrig.fb.dump["sensors"]
    n = len(wrig.fb.writes)
    for sid in (next(i for i, x in s.items() if x.get("type") == "Daylight"),
                next(i for i, x in s.items() if str(x.get("type", "")).startswith("CLIP"))):
        url = f"/api/write/config/sensor/{B}/{sid}/name"
        r = c.post(url, json={"name": "pwned"})
        assert r.status_code == 403 and r.json()["code"] == "OWNERSHIP", r.text
    for path, body in _DEVICE_CONFIG_ROUTES[:2]:
        url = f"/api/write/config/{path.replace(B, '001788FFFE000000')}"
        r = c.post(url, json=body)
        assert r.status_code == 403 and r.json()["reason"] == "bridge_not_writable", r.text
    url = f"/api/write/config/motion/{B}/3"
    assert c.post(url, json={"sensitivity": 1, "alert": "select"}).status_code == 400
    url = f"/api/write/config/light/{B}/{LIGHT}/name"
    r = c.post(url, json={"name": "x"}, headers={"x-hue-bridge-ui-csrf": "nope"})
    assert r.status_code == 403 and r.json()["reason"] == "csrf"
    r = c.post(url, json={"name": "x"}, headers={"origin": "https://evil.example"})
    assert r.status_code == 403 and r.json()["reason"] == "cross_origin"
    assert len(wrig.fb.writes) == n
