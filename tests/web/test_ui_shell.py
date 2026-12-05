"""UI shell (DESIGN.md): routes, physical-device collapsing, colour derivation, pins.

Runs against the 2026-10-19 fixtures through the real runtime (the `served` fixture in
`test_web.py`) and, for the routes, through the TLS `tests/fakebridge.py` too.
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from hue_bridge_ui.config import load
from hue_bridge_ui.prefs import PinStore
from hue_bridge_ui.runtime import Runtime, build_app
from hue_bridge_ui.web.colour import MATTE, WARM_DEFAULT, ct_to_rgb, group_colour, kelvin, light_rgb, xy_to_rgb
from hue_bridge_ui.web.model import build_house, collapse_devices, paint_css
from tests._fixtures import FIXTURES, HOUSE_ENV
from tests.web.test_web import Served, serve_offline

MIDDLE = "EC5EEDFFFEAF55DC"


@pytest.fixture
def served(tmp_path: Path) -> Iterator[Served]:
    """Unpoisoned fixtures (bridge slugs are the names' first words: front/back/middle/backyard).
    Escaping is covered by `test_web.test_bridge_names_render_inert` over the poisoned set."""
    yield from serve_offline(tmp_path, poison=False)

# Every route shape in DESIGN.md "Routes & deep links", with real ids from the 10-19 fixtures.
DESIGN_ROUTES = [
    "/", "/?f=zone", "/?f=all",
    "/room/middle/82", "/room/back/82", "/room/backyard/81", "/room/front/82",
    "/devices", "/devices?bridge=front", "/devices?bridge=back", "/devices?bridge=middle", "/devices?bridge=backyard",
    "/devices?q=dimmer", "/devices?bridge=none", "/devices?q=zz-no-such-device",
    "/devices/middle/light/8", "/devices/middle/plug/1", "/devices/middle/motion/3", "/devices/back/dial/93",
    "/devices/front/dimmer/26", "/devices/front/wall/74",
    "/program/middle/3", "/program/back/93", "/program/front/26", "/program/front/74",
    "/switches", "/switches?kind=dimmer", "/switches?kind=wall", "/switches?kind=dial", "/switches?kind=motion",
    "/scenes", "/scenes?room=middle/82", "/scenes?room=middle/82&q=re", "/scenes?q=relax",
    "/scenes/new", "/scenes/new?room=middle/82&mode=current", "/scenes/new?room=middle/82&mode=palette",
    "/scenes/new?room=middle/82&mode=gradient",
    "/scenes/middle/-LNyNJgLmKUDKXej/edit",
    "/effects", "/effects?tab=run&room=middle/82", "/effects?tab=bridge&room=middle/82", "/effects?tab=running",
    "/effects?tab=run&light=middle/8",
    "/capacity",
    "/static/favicon.svg", "/static/fonts/outfit-600.woff2",
]


@pytest.mark.parametrize("path", DESIGN_ROUTES)
def test_design_routes_render(served: Served, path: str) -> None:
    r = served.get(path)
    assert r.status_code == 200, (path, r.text[:400])


def test_back_compat_bridge_route_redirects(served: Served) -> None:
    # /bridge/<slug> is a page; the id form redirects to it
    r = served.get(f"/bridge/{MIDDLE}")
    assert r.status_code == 307 and r.headers["location"] == "/bridge/middle"


@pytest.mark.parametrize("path", ["/room/middle/9999", "/room/nowhere/1", "/devices/middle/light/9999",
                                  "/devices/middle/motion/4", "/program/middle/9999", "/scenes/middle/nope/edit",
                                  "/static/fonts/../app.py", "/static/fonts/evil.woff2"])
def test_unknown_ids_404(served: Served, path: str) -> None:
    assert served.get(path).status_code == 404


# ---------------------------------------------------------------- offline: every write control refuses inline

def _controls(html: str) -> list[str]:
    return re.findall(r"<(?:button|input)\b[^>]*>", html)


@pytest.mark.parametrize("path", ["/", "/room/middle/82", "/devices/middle/light/8"])
def test_offline_every_write_control_is_marked_read_only(served: Served, path: str) -> None:
    """Offline there is no writer: every write control (data-act) carries data-ro, so app.js shows the
    inline refusal and sends nothing (the first controls were `disabled`)."""
    html = served.get(path).text
    controls = [c for c in _controls(html) if 'type="search"' not in c and 'type="hidden"' not in c
                and 'class="undo"' not in c  # the toast's undo button posts only a receipt it was handed
                and 'class="clr"' not in c  # home search's clear button only empties the search box
                and 'data-more' not in c  # a room light row's chevron only opens its drawer
                and 'data-pin=' not in c]  # the demo house's pin button: data-ro, answers the demo note (below)
    assert controls, path
    writes = [c for c in controls if "data-act=" in c and 'data-act="save"' not in c]
    assert all('data-ro="1"' in c for c in writes), [c for c in writes if 'data-ro="1"' not in c][:3]
    assert all("data-act=" in c or " disabled" in c for c in controls), \
        [c for c in controls if "data-act=" not in c and " disabled" not in c][:3]
    assert re.search(r'data-act="toggle" data-k="', html) or path.startswith("/program"), path
    assert all('data-ro="1"' in c for c in controls if 'data-pin=' in c)
    assert "<form" not in html.replace('<form class="searchrow" method="get"', "")  # only GET search forms
    assert 'method="post"' not in html.lower()


@pytest.mark.parametrize("path", ["/program/back/93", "/program/middle/3", "/program/middle/60/plan?g=82&b4_short_release=off"])
def test_offline_programmer_is_get_only_and_install_is_off(served: Served, path: str) -> None:
    """The programmer's own form is a GET form (it edits a draft, never the bridge); the one
    install control renders disabled offline and posts nothing."""
    html = served.get(path).text
    # the one POST form allowed: the plan page's "open in the generic editor", a CSRF-protected compile/preview
    # (writes nothing) that carries canonical source in its body, never a URL
    preview = re.compile(r'<form class="hint" method="post" action="/automations/[^/"]+/source">')
    forms = [f for f in re.findall(r"<form\b[^>]*>", html) if not preview.fullmatch(f)]
    assert ("/plan" in path or forms) and all('method="get"' in f or 'id="installform"' in f
                                              or 'id="uninstallform"' in f for f in forms), forms
    assert 'method="post"' not in preview.sub("", html).lower()
    assert not re.search(r'<button type="submit" class="pbtn pri">Install', html)  # never enabled offline


# ---------------------------------------------------------------- CSP: one hashed <style>, no inline style

def test_pages_carry_no_inline_style_and_a_hashed_paint_block(served: Served) -> None:
    import base64
    import hashlib
    for path in ("/", "/room/middle/82", "/scenes", "/capacity"):
        r = served.get(path)
        assert ' style="' not in r.text, path
        blocks = re.findall(r"<style>(.*?)</style>", r.text, re.S)
        assert len(blocks) == 1, path
        digest = base64.b64encode(hashlib.sha256(blocks[0].encode()).digest()).decode()
        csp = r.headers["content-security-policy"]
        assert f"'sha256-{digest}'" in csp and "script-src 'self'" in csp and "default-src 'none'" in csp


class _OneLightView:
    """Minimal StateView: bridges named by the caller, one lit light + one room each."""

    def __init__(self, names: dict[str, str], light_name: str = "Lamp") -> None:
        self.names, self.light_name = names, light_name

    def bridge_ids(self) -> list[str]:
        return list(self.names)

    def items(self, bridge_id: str, cls: str) -> list[tuple[str, dict[str, Any]]]:
        if cls == "lights":
            return [("1", {"name": self.light_name, "type": "Extended color light",
                           "state": {"on": True, "bri": 200, "xy": [0.6, 0.35], "colormode": "xy"}})]
        if cls == "groups":
            return [("5", {"name": f"Den {bridge_id}", "type": "Room", "lights": ["1"]})]
        return []

    def bridge_meta(self, bridge_id: str) -> dict[str, Any]:
        return {"name": self.names[bridge_id], "reachable": True}

    def our_key_tokens(self, bridge_id: str) -> frozenset[str]:
        return frozenset()

    def health(self) -> dict[str, Any]:
        return {}

    def state(self) -> dict[str, Any]:
        return {}


def test_paint_marker_in_a_bridge_name_cannot_move_the_css() -> None:
    """A light named with the old fixed slot marker renders in <title> before <style>; the CSS must
    still land in the hashed block (regression: it landed in <title> and the CSP hash mismatched)."""
    import base64
    import hashlib

    from fastapi.testclient import TestClient

    from hue_bridge_ui.web.app import create_app
    view = _OneLightView({"BA": "Middle bridge"}, light_name="Lamp /*hue_bridge_ui:paint*/")
    app = create_app(view, secret=b"s" * 16, principals=frozenset({"ace"}), allowed_hosts=frozenset({"ui.example"}))
    r = TestClient(app).get("/devices/middle/light/1",
                            headers={"host": "ui.example", "x-hue-bridge-ui-secret": "s" * 16, "x-hue-bridge-ui-principal": "ace"})
    assert r.status_code == 200
    (block,) = re.findall(r"<style>(.*?)</style>", r.text, re.S)
    assert ".c-" in block
    title = re.search(r"<title>(.*?)</title>", r.text, re.S)
    assert title is not None and "{" not in title.group(1)
    digest = base64.b64encode(hashlib.sha256(block.encode()).digest()).decode()
    assert f"'sha256-{digest}'" in r.headers["content-security-policy"]


def test_colliding_bridge_slugs_fall_back_to_ids() -> None:
    house = build_house(_OneLightView({"BA": "Hue bridge one", "BB": "Hue bridge two", "BC": "Attic"}))
    assert [b.slug for b in house.bridges] == ["ba", "bb", "attic"]
    g = house.group("bb", "5")
    assert g is not None and g.name == "Den BB" and g.href == "/room/bb/5"
    assert all(sc.slug == "bb" for sc in house.bridges[1].scenes)


def test_paint_css_drops_anything_off_grammar() -> None:
    css = paint_css(["cffb46a", "g0a0b0c5", "pff000091", "pff00009", "pff000090", "w050", "l100", "c}</style><script>",
                     "cZZZZZZ", "g0a0b0c0", "a1122339", "x123456"])
    assert ".c-ffb46a{--g:#ffb46a}" in css and ".g-0a0b0c-5{" in css and ".p-ff000091{" in css
    assert "p-ff00009{" not in css and "p-ff000090" not in css  # a band needs a light count 1..9
    assert ".w-50{width:50%}" in css and ".l-100{left:100%}" in css and ".a-112233-9{" in css
    assert "<" not in css and "script" not in css and "ZZ" not in css and "g-0a0b0c-0" not in css
    assert css.count("{") == 6


# ---------------------------------------------------------------- physical-device collapsing (10-19 fixtures)

@pytest.fixture(scope="module")
def house_rt(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Runtime]:
    d = tmp_path_factory.mktemp("house")
    with Runtime(load({**HOUSE_ENV, "HUE_BRIDGE_UI_DB": str(d / "s.db")}, offline=FIXTURES)) as rt:
        rt.start_offline(FIXTURES)
        yield rt


def test_house_counts_match_design_md(house_rt: Runtime) -> None:
    # DESIGN.md "Devices": 82 lights, 18 plugs, 17 dimmers, 30 wall modules, 2 tap dials,
    # 12 motion sensors (6 indoor, 6 outdoor).
    assert build_house(house_rt).counts() == {"lights": 82, "plugs": 18, "dimmer": 17, "wall": 30, "dial": 2,
                                              "motion": 12, "motion_indoor": 6, "motion_outdoor": 6}


def test_companions_fold_into_one_device(house_rt: Runtime) -> None:
    house = build_house(house_rt)
    motions = [d for d in house.devices if d.kind == "motion"]
    assert all(len(d.entries) == 3 for d in motions)
    assert all(sorted(e.get("type", "") for _, e in d.entries) == ["ZLLLightLevel", "ZLLPresence", "ZLLTemperature"]
               for d in motions)
    dials = [d for d in house.devices if d.kind == "dial"]
    assert sorted(d.name for d in dials) == ["Sam's Bathroom Tap Dial", "Sam's Room Tap Dial"]
    assert all([e.get("type") for _, e in d.entries] == ["ZLLSwitch", "ZLLRelativeRotary"] for d in dials)
    # every ZLL entry is in exactly one device; no CLIP/Daylight entry is a device
    for b in house.bridges:
        zll = {sid for sid, s in house_rt.items(b.id, "sensors") if str(s.get("type", "")).startswith("ZLL")}
        folded = [sid for d in b.devices for sid, _ in d.entries]
        assert sorted(folded) == sorted(zll), b.name
    # walls report the input count their configured devicemode gives: in this
    # baseline only the Guest Bathroom RDM004 is dualrocker; the other 23 RDM004s are singlerocker
    walls = [d for d in house.devices if d.kind == "wall"]
    assert sum(d.inputs == 2 for d in walls) == 1 and sum(d.inputs == 1 for d in walls) == 29
    assert [d.name for d in walls if d.inputs == 2] == ["Guest Bathroom Switch"]


def test_collapse_falls_back_to_adjacent_ids_without_uniqueid() -> None:
    def s(t: str, m: str, name: str = "x") -> dict[str, Any]:
        return {"type": t, "modelid": m, "name": name, "state": {}, "config": {}}
    rows = [("3", s("ZLLPresence", "SML003", "Hall")), ("4", s("ZLLLightLevel", "SML003")),
            ("5", s("ZLLTemperature", "SML003")), ("9", s("ZLLRelativeRotary", "RDM002", "Dial")),
            ("10", s("ZLLSwitch", "RDM002", "Dial")), ("11", s("ZLLSwitch", "RWL022")), ("12", s("CLIPPresence", "X"))]
    out = collapse_devices(rows)
    assert [(k, [i for i, _ in e]) for k, e in out] == [("motion", ["3", "4", "5"]), ("dial", ["10", "9"]),
                                                       ("dimmer", ["11"])]


def test_devices_page_header_counts(served: Served) -> None:
    t = served.get("/devices").text
    assert "82 lights · 18 plugs · 17 dimmers · 30 wall modules · 2 tap dials · 12 motion sensors (6 indoor, 6 outdoor)" in t
    # one bridge expanded by default; a search expands every bridge that matches
    assert t.count('class="bridge open"') == 1
    q = served.get("/devices?q=tap%20dial").text
    assert q.count("Tap Dial") >= 2 and 'class="bridge open"' in q


def test_switches_kind_filter(served: Served) -> None:
    assert served.get("/switches?kind=dial").text.count('class="acc"') == 2
    assert served.get("/switches?kind=motion").text.count('class="acc"') == 12
    assert served.get("/switches?kind=dimmer").text.count('class="acc"') == 17
    assert served.get("/switches").text.count('class="acc"') == 61


def test_scenes_grouped_by_room_with_search(served: Served) -> None:
    t = served.get("/scenes?room=middle/82").text
    assert t.count('<details class="sgroup"') == 1 and "Sam&#39;s Closet" in t
    assert served.get("/scenes?q=zz-no-such-scene").text.count('<details class="sgroup"') == 0


# ---------------------------------------------------------------- colour derivation (DESIGN.md "Overview")

def test_colour_known_values() -> None:
    # identical to the approved reference's JS (design/r2/index.html) on these inputs
    assert xy_to_rgb(0.5046, 0.4161) == (255, 188, 82)
    assert xy_to_rgb(0.144, 0.203) == (0, 170, 255)
    assert xy_to_rgb(0.6915, 0.3083) == (255, 39, 0)
    assert ct_to_rgb(153) == (255, 254, 250) and ct_to_rgb(370) == (255, 167, 88) and ct_to_rgb(500) == (255, 137, 14)
    assert kelvin(370) == 2700 and kelvin(153) == 6550
    assert light_rgb({"colormode": "ct", "ct": 370, "xy": [0.17, 0.7]}) == ct_to_rgb(370)
    assert light_rgb({"colormode": "xy", "ct": 370, "xy": [0.17, 0.7]}) == xy_to_rgb(0.17, 0.7)
    assert light_rgb({"on": True}) == WARM_DEFAULT
    assert group_colour([{"on": False, "xy": [0.3, 0.3]}]).rgb == MATTE


xy = st.floats(min_value=0.0, max_value=1.0, allow_nan=False)


@settings(max_examples=300, deadline=None)
@given(x=xy, y=st.floats(min_value=0.01, max_value=1.0, allow_nan=False))
def test_xy_to_rgb_is_bounded_and_has_a_full_channel(x: float, y: float) -> None:
    c = xy_to_rgb(x, y)
    assert all(0 <= v <= 255 for v in c)
    assert max(c) == 255  # normalised: the hue of the light, not its luminance


@settings(max_examples=300, deadline=None)
@given(ct=st.integers(min_value=100, max_value=1000))
def test_ct_to_rgb_warmth_is_monotone(ct: int) -> None:
    c, warmer = ct_to_rgb(ct), ct_to_rgb(ct + 10)
    assert all(0 <= v <= 255 for v in c)
    assert warmer[2] <= c[2] and warmer[1] <= c[1]  # more mireds -> warmer: blue and green never rise
    assert c[0] >= c[2]  # inside 1700-6500 K red is never below blue


@settings(max_examples=200, deadline=None)
@given(lights=st.lists(st.fixed_dictionaries({
    "on": st.booleans(), "bri": st.integers(1, 254), "colormode": st.sampled_from(["xy", "ct"]),
    "xy": st.tuples(xy, st.floats(min_value=0.01, max_value=1.0, allow_nan=False)).map(list),
    "ct": st.integers(153, 500)}), max_size=8))
def test_group_colour_is_inside_its_members_hull(lights: list[dict[str, Any]]) -> None:
    gc = group_colour(lights)
    lit = [light_rgb(s) for s in lights if s["on"]]
    if not lit:
        assert gc.rgb == MATTE and gc.lum == 0
        return
    assert 0 < gc.lum <= 1
    for ch in range(3):
        assert min(c[ch] for c in lit) - 1 <= gc.rgb[ch] <= max(c[ch] for c in lit) + 1


def test_tile_glow_uses_bridge_colour(served: Served) -> None:
    # a lit room's tile carries a glow class minted from its lights' colour, and the class is defined
    house = build_house(served.rt)
    lit = next(g for g in house.groups if g.type == "Room" and g.lit)
    hx = "%02x%02x%02x" % lit.colour.rgb
    t = served.get("/").text
    assert f"g-{hx}-" in t and f".g-{hx}-" in t.split("<style>", 1)[1].split("</style>", 1)[0]


def test_no_ink3_on_readable_text() -> None:
    css = (Path(__file__).resolve().parents[2] / "hue_bridge_ui/web/static/style.css").read_text()
    # Ink-3 is defined as a token and may draw borders; it is never a text colour (DESIGN.md "Colors")
    for rule in re.findall(r"[^{}]+\{[^}]*\}", css):
        body = rule.split("{", 1)[1]
        assert not re.search(r"(?<![-\w])color:\s*(var\(--ink-3\)|#7c7870)", body, re.I), rule.strip()[:120]


# ---------------------------------------------------------------- favourites: pins are local prefs, not bridge writes

def test_pins_roundtrip_and_survive_a_cache_rebuild(tmp_path: Path) -> None:
    db = tmp_path / "s.db"
    with Runtime(load({**HOUSE_ENV, "HUE_BRIDGE_UI_DB": str(db)}, offline=FIXTURES)) as rt:
        rt.start_offline(FIXTURES)
        rt.prefs.add(MIDDLE, "82")
        rt.prefs.add(MIDDLE, "82")
        rt.start_offline(FIXTURES)  # rebuild() replaces resources rows only
        other = PinStore(db)
        try:
            assert other.pins() == [(MIDDLE, "82")]
        finally:
            other.close()
        assert rt.prefs.remove(MIDDLE, "82") and not rt.prefs.remove(MIDDLE, "82")


def test_pinned_room_shows_on_home(served: Served) -> None:
    assert "Pin a room from its page" in served.get("/").text
    served.rt.prefs.add(MIDDLE, "82")
    t = served.get("/").text
    pinned_row = t.split(">Pinned<", 1)[1].split('class="searchrow"', 1)[0]
    assert 'href="/room/middle/82"' in pinned_row
    assert "Pin a room from its page" not in pinned_row
    assert "Pinned on Home" in served.get("/room/middle/82").text


def test_home_has_one_pinned_row_and_no_lit_now(served: Served) -> None:
    """Owner request: the Lit now row repeated the room wall (lit first), so it is gone."""
    for path in ("/", "/?f=room", "/?f=zone"):
        html = served.get(path).text
        assert "Lit now" not in html and "Nothing is on" not in html and "Everything else is off" not in html
        favs = html.split('<div class="favs">', 1)[1].split('class="searchrow"', 1)[0]
        assert favs.count('class="favrow"') == 1 and '<span class="caps">Pinned</span>' in favs
    served.rt.prefs.add(MIDDLE, "82")
    favs = served.get("/").text.split('<div class="favs">', 1)[1].split('class="searchrow"', 1)[0]
    assert favs.count('class="favrow"') == 1 and "Lit now" not in favs and 'href="/room/middle/82"' in favs


_TILE = re.compile(r'<article class="tile[^"]*" data-name="([^"]+)".*?<span data-f="count"><b>(\d+)</b>/\d+ on', re.S)


@pytest.mark.parametrize("flt", ["all", "room", "zone"])
def test_home_tiles_are_lit_first_then_by_name(served: Served, flt: str) -> None:
    """The room wall is the only 'what is on' view on Home now: lit tiles first, then by name, per filter."""
    tiles = [(name, int(n) > 0) for name, n in _TILE.findall(served.get(f"/?f={flt}").text)]
    assert tiles and any(lit for _, lit in tiles) and not all(lit for _, lit in tiles), tiles  # fixture has both
    assert tiles == sorted(tiles, key=lambda t: (not t[1], t[0].lower()))


def test_pin_cli(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]) -> None:
    from hue_bridge_ui.runtime import main
    monkeypatch.setenv("HUE_BRIDGE_UI_DB", str(tmp_path / "p.db"))
    assert main(["pin", "add", f"{MIDDLE}/82"]) == 0
    assert main(["pin", "ls"]) == 0 and f"{MIDDLE}/82" in capsys.readouterr().out
    assert main(["pin", "rm", f"{MIDDLE}/82"]) == 0 and main(["pin", "rm", f"{MIDDLE}/82"]) == 1
    assert main(["pin", "add", "nonsense"]) == 2


# ---------------------------------------------------------------- the same routes against the TLS fake bridge

def test_design_routes_against_fakebridge(tmp_path: Path, live: Any) -> None:
    """Live mode end to end: ReadOnlyBridgeClient -> poll -> cache -> every DESIGN.md route."""
    import threading
    import time

    import uvicorn

    secret = secrets.token_urlsafe(32)
    (tmp_path / "secret").write_text(secret)
    sock = tmp_path / "s.sock"
    env = {"HUE_BRIDGE_UI_BRIDGES": f"{live.bridge_id}@127.0.0.1:{live.port}", f"HUE_BRIDGE_UI_KEYFILE_{live.bridge_id}":
           str(live.keyfile), "HUE_BRIDGE_UI_CA": str(live.pki.ca), "HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"),
           "HUE_BRIDGE_UI_SOCKET": str(sock), "HUE_BRIDGE_UI_DB": str(tmp_path / "d.db"), "HUE_BRIDGE_UI_SSE": "0"}
    rt = Runtime(load({**HOUSE_ENV, **env}))
    rt.start_live(threads=False)
    server = uvicorn.Server(uvicorn.Config(build_app(rt), uds=str(sock), log_level="warning"))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(200):
        if server.started:
            break
        time.sleep(0.02)
    http = httpx.Client(transport=httpx.HTTPTransport(uds=str(sock)), timeout=10)
    try:
        h = {"host": "ui.example", "x-hue-bridge-ui-secret": secret, "x-hue-bridge-ui-principal": "ace"}
        for path in ("/", "/room/middle/82", "/devices", "/devices?bridge=middle", "/devices/middle/light/8",
                     "/devices/middle/motion/3", "/program/middle/3", "/switches?kind=motion", "/scenes",
                     "/scenes?room=middle/82", "/scenes/new?room=middle/82&mode=gradient", "/effects?tab=run",
                     "/capacity"):
            r = http.get(f"http://ui.example{path}", headers=h)
            assert r.status_code == 200, (path, r.text[:300])
        cap = http.get("http://ui.example/capacity", headers=h).text
        assert "128 / 250" in cap  # live /capabilities from the fake: rules total 250, available 122
        methods = {m for m, _ in live.fb.calls}
        assert methods == {"GET"}, methods  # rendering every screen sent the bridge no mutating request
    finally:
        http.close()
        server.should_exit = True
        t.join(5)
        rt.close()


def test_read_only_words_are_one_sentence_naming_no_bridge(served: Served) -> None:
    """The read-only sentence is one string, byte-identical in static/app.js and the templates' global,
    and names no bridge (every configured bridge is writable by default; read-only is a setting)."""
    from hue_bridge_ui.web.app import DEMO_TEXT, RO_TEXT
    js = (Path(__file__).resolve().parents[2] / "hue_bridge_ui/web/static/app.js").read_text()
    m = re.search(r'const RO_WORDS = "([^"]*)";', js)
    assert m and m[1] == RO_TEXT
    d = re.search(r'const DEMO_TEXT = "([^"]*)";', js)  # the offline demo house's refusal, same bytes both sides
    assert d and d[1] == DEMO_TEXT and not any(n.lower() in DEMO_TEXT.lower() for n in ("read-only", "Middle"))
    assert "read-only for this bridge" in RO_TEXT and "nothing was sent" in RO_TEXT
    names = {b.name.split()[0] for b in build_house(served.rt).bridges} | {b.id for b in build_house(served.rt).bridges}
    assert names and not any(n.lower() in RO_TEXT.lower() for n in names), names
    for tpl in ("_plan.html", "automations.html", "program.html"):
        src = (Path(__file__).resolve().parents[2] / "hue_bridge_ui/web/templates" / tpl).read_text()
        assert "{{ RO_TEXT }}" in src and "Middle" not in src, tpl

