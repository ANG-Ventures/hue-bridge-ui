"""Scene cards paint what a scene STORES.

Cause on main: `Scene.swatch` was `[lt.rgb for lt in self.lights[:5]]`, the lights' CURRENT colours, so every
scene of a room got the room's present colour and every card looked the same. The v1 scene list carries no
`lightstates`; they come from `GET /scenes/<id>`, now read by the poll thread (`hue_bridge_ui.bridge.scenestates`) and
cached per scene, so a page load still makes no bridge request.

Fixture: `tests/fixtures/house-a/192.0.2.201/v1_scene_lightstates.json` is the `lightstates` of all 95
Middle scenes taken from a normalised bridge snapshot (a GET-only read; no key or username in it).
"""

from __future__ import annotations

import json
import re
import secrets
from collections.abc import Iterator, Mapping
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hue_bridge_ui.bridge import cache as bcache
from hue_bridge_ui.bridge import client as bclient
from hue_bridge_ui.bridge import scenestates
from hue_bridge_ui.bridge.cache import ResourceCache
from hue_bridge_ui.config import load
from hue_bridge_ui.runtime import Runtime, build_app
from hue_bridge_ui.web import model
from hue_bridge_ui.web.colour import MATTE, hue_name, light_rgb
from tests._fixtures import FIXTURES, HOUSE_ENV
from tests.writer.conftest import WRig
from tests.writer.conftest import wrig as wrig  # noqa: F401 - the writable fake bridge fixture, used by name

B = "EC5EEDFFFEAF55DC"
LS_FILE = FIXTURES / "192.0.2.201" / "v1_scene_lightstates.json"
CARD = re.compile(r'<div class="scard([^"]*)"><div class="sw ([^"]+)">(?:<i class="own [^>]*></i>)?</div>.*?<div class="t">([^<]*)</div>'
                  r'(?:<div class="cue">([^<]*)</div>)?\s*<div class="n">([^<]*)</div>', re.S)


def _cards(html: str) -> list[tuple[str, str, str, str, str]]:
    return [(m.group(1), m.group(2), m.group(3).replace("\u2060", ""), m.group(4) or "", m.group(5)) for m in CARD.finditer(html)]


def _hex(rgb: tuple[int, int, int]) -> str:
    return "%02x%02x%02x" % rgb


@pytest.fixture(scope="module")
def offline() -> Iterator[TestClient]:
    import tempfile
    tmp = Path(tempfile.mkdtemp())
    secret = secrets.token_urlsafe(32)
    (tmp / "secret").write_text(secret)
    settings = load({**HOUSE_ENV, "HUE_BRIDGE_UI_SECRET_FILE": str(tmp / "secret"), "HUE_BRIDGE_UI_DB": str(tmp / "d.db")}, offline=FIXTURES)
    with Runtime(settings) as rt:
        rt.start_offline(FIXTURES)
        with TestClient(build_app(rt), base_url="http://ui.example",
                        headers={"x-hue-bridge-ui-secret": secret, "x-hue-bridge-ui-principal": "ace"}) as c:
            yield c


def _scene_ids(group: str) -> dict[str, list[str]]:
    dump = json.loads((FIXTURES / "192.0.2.201" / "v1_full.json").read_text())
    out: dict[str, list[str]] = {}
    for sid, s in dump["scenes"].items():
        if s.get("group") == group:
            out.setdefault(s["name"], []).append(sid)
    return out


# ---------------------------------------------------------------- the colour path (fails on main)

def test_web_and_bridge_name_the_same_cache_class() -> None:
    assert model.SCENE_STATES == bcache.SCENE_STATES


def test_room_cards_carry_each_scenes_stored_colours(offline: TestClient) -> None:
    """Dotvz & Dgifulio (middle/85): every card is painted from its own stored light-states, so a room's cards
    no longer share one swatch, and Red carries exactly the colours Red stores (red xy + 2700 K white)."""
    page = offline.get("/room/middle/85").text
    cards = _cards(page)
    assert len(cards) == 16
    assert len({sw for _, sw, *_ in cards}) >= 14  # on main: 1 (all `s-ff2749ff4803`, the lights' current colours)
    ls = json.loads(LS_FILE.read_text())
    (red_id,) = _scene_ids("85")["Red"]
    want = [_hex(light_rgb(ls[red_id][lid])) for lid in ("16", "27")]
    red = next(sw for _, sw, t, *_ in cards if t == "Red")
    assert red == f"p-{want[0]}91{want[1]}91", red  # two bands, full brightness, one light each
    css = page.split("<style", 1)[1].split("</style>", 1)[0]
    assert f".{red}{{" in css


def test_brightness_and_off_reach_the_band() -> None:
    lt = model.Light(bid=B, id="1", name="a", product="", type="Extended color light", on=False, bri=254,
                     reachable=True, plug=False, state={"on": False, "xy": [0.3, 0.3], "colormode": "xy"},
                     rgb=(1, 2, 3), body={"capabilities": {"control": {"colorgamut": [], "ct": {"min": 153, "max": 500}}}})
    lt2 = model.Light(**{**lt.__dict__, "id": "2", "rooms": []})
    sc = model.Scene(bid=B, id="s", name="x", type="GroupScene", group=None, lights=[lt, lt2], owner="", locked=False,
                     stored={"1": {"on": True, "bri": 25, "ct": 370}, "2": {"on": False}})
    bands = sc.bands
    assert bands is not None and [(bd.on, bd.n) for bd in bands] == [(True, 1), (False, 1)]
    tok = model.Paint().bands(bands)
    assert tok == f"p-{_hex(light_rgb({'ct': 370}))}11{_hex(MATTE)}01", tok
    assert sc.words == "2700 K warm"


def test_a_scene_that_stores_no_colour_says_keeps_its_colour() -> None:
    """Rainbow (Laundry, middle/83) stores only `on` + `bri`: no colour is invented for it."""
    lt = model.Light(bid=B, id="1", name="a", product="", type="Extended color light", on=True, bri=254,
                     reachable=True, plug=False, state={"on": True, "xy": [0.6, 0.3], "colormode": "xy"},
                     rgb=(255, 0, 0), body={"capabilities": {"control": {"colorgamut": []}}})
    sc = model.Scene(bid=B, id="s", name="Rainbow", type="GroupScene", group=None, lights=[lt], owner="",
                     locked=False, stored={"1": {"on": True, "bri": 254}})
    assert sc.bands is not None and sc.bands[0].keep
    assert model.Paint().bands(sc.bands) == "p-00000091"
    assert sc.words == "keeps its colour"


def test_unread_scenes_are_labelled_not_painted(offline: TestClient) -> None:
    """Front's fixture has no light-states: a card says so and carries the neutral `p-none`, never a colour, unless
    the scene has a v2 palette (the fixture's v2 dump), which it paints."""
    v1 = json.loads((FIXTURES / "192.0.2.122" / "v1_full.json").read_text())
    v2 = json.loads((FIXTURES / "192.0.2.122" / "v2_all.json").read_text())
    pal = {v1["scenes"][s["id_v1"].split("/")[-1]]["name"] for s in (v2["data"] if isinstance(v2, dict) else v2)
           if s.get("type") == "scene" and scenestates.palette_of(s) and s["id_v1"].split("/")[-1] in v1["scenes"]
           and v1["scenes"][s["id_v1"].split("/")[-1]].get("group") == "82"}
    cards = _cards(offline.get("/room/front/82").text)
    assert cards and any(sw == "p-none" for _, sw, *_ in cards) and pal
    for _, sw, t, _, n in cards:
        if t not in pal:
            assert sw == "p-none" and "colours not read yet" in n, (t, sw, n)
    for t in pal:  # a same-name scene without a palette keeps its own unread card
        assert any(sw != "p-none" and "colours not read yet" not in n for _, sw, tt, _, n in cards if tt == t), t


# ---------------------------------------------------------------- duplicates

def test_identical_same_name_scenes_show_once(offline: TestClient) -> None:
    rainbow = _scene_ids("83")["Rainbow"]
    assert len(rainbow) == 2
    cards = [c for c in _cards(offline.get("/room/middle/83").text) if c[2] == "Rainbow"]
    assert len(cards) == 1 and "2 identical copies" in cards[0][4]


def test_differing_same_name_scenes_are_told_apart_by_what_differs(offline: TestClient) -> None:
    page = offline.get("/room/middle/85").text
    cards = _cards(page)
    for name in ("Read", "Relax"):
        ids = _scene_ids("85")[name]
        mine = [c for c in cards if c[2] == name]
        assert len(mine) == 2
        assert len({c[1] for c in mine}) == 2 and all(c[3] == "" for c in mine), mine  # told apart by the strip
        assert not any(i[:4] in c[4] or i[:4] in c[3] for i in ids for c in mine)  # no id fragment (the old short-id cue)
    energize = [c for c in _cards(offline.get("/room/middle/83").text) if c[2] == "Energize"]
    assert len({c[1] for c in energize}) == 2 and [c[3] for c in energize] == ["", ""]


# ---------------------------------------------------------------- "now"

def _light(state: Mapping[str, Any]) -> model.Light:
    return model.Light(bid=B, id="1", name="a", product="", type="Extended color light", on=bool(state.get("on")),
                       bri=int(state.get("bri", 254)), reachable=True, plug=False, state=state,
                       rgb=light_rgb(state), body={"capabilities": {"control": {"colorgamut": []}}})


@pytest.mark.parametrize(("now", "stored", "want"), [
    ({"on": True, "bri": 120, "ct": 370, "colormode": "ct"}, {"on": True, "bri": 121, "ct": 370}, True),
    ({"on": True, "bri": 120, "ct": 370, "colormode": "ct"}, {"on": True, "bri": 160, "ct": 370}, False),
    ({"on": True, "bri": 120, "xy": [0.5, 0.4], "colormode": "xy"}, {"on": True, "bri": 120, "ct": 370}, False),
    ({"on": True, "bri": 254, "xy": [0.6701, 0.3241], "colormode": "xy"}, {"on": True, "xy": [0.6699, 0.3245]}, True),
    ({"on": False, "bri": 254}, {"on": False}, True),
    ({"on": True, "bri": 254}, {"on": False}, False),
])
def test_now_is_claimed_only_on_a_full_match(now: dict[str, Any], stored: dict[str, Any], want: bool) -> None:
    sc = model.Scene(bid=B, id="s", name="x", type="GroupScene", group=None, lights=[_light(now)], owner="",
                     locked=False, stored={"1": stored})
    assert sc.now is want


def test_now_compares_a_stored_effect_and_needs_every_listed_light() -> None:
    """A stored effect must match the live one, and a scene light the cache does
    not have makes the scene unprovable."""
    lt = _light({"on": True, "bri": 120, "effect": "none"})
    stored = {"1": {"on": True, "bri": 120, "effect": "colorloop"}}
    sc = model.Scene(bid=B, id="s", name="x", type="GroupScene", group=None, lights=[lt], owner="", locked=False,
                     stored=stored)
    assert sc.now is False
    sc.stored = {"1": {"on": True, "bri": 120, "effect": "none"}}
    assert sc.now is True
    sc.body = {"lights": ["1", "2"]}  # light 2 is not in the cache
    assert sc.now is False and sc.fingerprint() is None


def _pair(a: dict[str, Any], b: dict[str, Any], lights: tuple[int, int] = (1, 1)) -> list[model.SceneCard]:
    lts = [_light({"on": True, "bri": 120, "ct": 370, "colormode": "ct"})]
    lts.append(model.Light(**{**lts[0].__dict__, "id": "2", "rooms": []}))
    out = []
    for sid, st, n in (("a", a, lights[0]), ("b", b, lights[1])):
        out.append(model.Scene(bid=B, id=sid, name="Relax", type="GroupScene", group=None, lights=lts[:n], owner="",
                               locked=False, stored=None if st is None else {lt.id: st for lt in lts[:n]}))
    return model.scene_cards(out)


def test_same_name_scenes_that_differ_only_in_fade_time_are_not_collapsed() -> None:
    """A regression case."""
    st = {"on": True, "bri": 120, "ct": 370}
    assert len(_pair({**st, "transitiontime": 0}, {**st, "transitiontime": 100})) == 2
    assert len(_pair(dict(st), dict(st))) == 1


def test_a_chip_names_the_light_count_when_only_the_count_differs() -> None:
    """Cards show "N lights"; chips do not, so their cue carries it."""
    st = {"on": True, "bri": 120, "ct": 370}
    cards = _pair(dict(st), dict(st), lights=(1, 2))
    assert len(cards) == 2 and [c.cue for c in cards] == ["", ""]
    assert [c.chip_cue for c in cards] == ["1 light", "2 lights"]


_XY = {"red": [0.675, 0.322], "green": [0.17, 0.7], "blue": [0.153, 0.048], "violet": [0.25, 0.1],
       "teal": [0.17, 0.35], "amber": [0.56, 0.41]}


def _rainbow(orders: list[tuple[str, ...]], bri: list[int]) -> list[model.SceneCard]:
    """Same-name scenes over the same 3 colour lights, each storing `orders[i]` down the light list."""
    lts = [model.Light(**{**_light({"on": True, "bri": 200, "xy": [0.3, 0.3], "colormode": "xy"}).__dict__,
                          "id": str(i)}) for i in (1, 2, 3)]
    return model.scene_cards([
        model.Scene(bid=B, id=f"s{n}", name="Rainbow Mix-Animation", type="GroupScene", group=None, lights=lts,
                    owner="", locked=False, stored={lt.id: {"on": True, "bri": b, "xy": _XY[c]} for lt, c in zip(lts, o)})
        for n, (o, b) in enumerate(zip(orders, bri, strict=True))])


_WORDS = re.compile(r"\b(amber|blue|gold|green|magenta|red|teal|violet|white|mixed colours|warm|cool|neutral|"
                    r"keeps? (its|their) colours?)\b")


def test_same_name_cards_are_told_apart_by_their_strips_not_colour_words() -> None:
    """Owner request, 2026-11-22: no colour words under a scene; the strip shows the colours.
    The deployed /room/front/82 listed six words per card ("blue · green · red · red · blue · green"): the sorted colours
    column plus the per-light column, both appended. Every card paints a different strip, so none needs a cue."""
    orders = [("red", "green", "blue"), ("green", "blue", "red"), ("blue", "red", "green"), ("amber", "violet", "teal"),
              ("teal", "amber", "violet")]
    cards = _rainbow(orders, [200] * 5)
    assert len(cards) == 5 and [c.cue for c in cards] == [""] * 5 and [c.chip_cue for c in cards] == [""] * 5
    for c, o in zip(cards, orders, strict=True):
        assert [hue_name(bd.rgb) for bd in c.sc.bands or []] == list(o)  # every stored colour, in stored order


def test_same_name_scenes_painting_the_same_strip_get_a_save_date_never_colour_words() -> None:
    cards = _rainbow([("red", "green", "blue"), ("red", "green", "blue")], [200, 200])
    assert len(cards) == 1  # identical: one card, "2 identical copies"
    a, b = _rainbow([("red", "green", "blue"), ("red", "green", "blue")], [200, 201])  # same strip, not identical
    assert (a.cue, b.cue) == ("version 1", "version 2")
    a.sc.body, b.sc.body = {"lastupdated": "2024-12-02T10:00:00"}, {"lastupdated": "2025-02-20T10:00:00"}
    _ = model._cue([a, b])
    assert (a.cue, b.cue) == ("saved 2 Dec 2024", "saved 20 Feb 2025")
    assert not any(_WORDS.search(x) for x in (a.cue, b.cue, a.chip_cue, b.chip_cue))
    c = model.SceneCard(a.sc, cue="saved 2 Dec 2024 · version 1")
    assert c.cue_line == "saved 2 Dec 2024\u00a0· version 1"  # a wrapped cue never starts with "·"


def test_keep_colour_strips_that_paint_the_same_hatch_get_a_save_date() -> None:
    """A keep-colour band is painted as the same hatch at any brightness, so two scenes that
    differ only there look the same and get their save dates."""
    lt = model.Light(**{**_light({"on": True, "bri": 200, "xy": [0.3, 0.3], "colormode": "xy"}).__dict__})
    scs = [model.Scene(bid=B, id=f"s{i}", name="Relax", type="GroupScene", group=None, lights=[lt], owner="",
                       locked=False, stored={"1": {"on": True, "bri": bri}}, body={"lastupdated": ts})
           for i, (bri, ts) in enumerate(((60, "2024-12-02T10:00:00"), (200, "2025-02-20T10:00:00")))]
    assert all(bd.keep for sc in scs for bd in sc.bands or [])  # both paint one keep-colour hatch
    assert [c.cue for c in model.scene_cards(scs)] == ["saved 2 Dec 2024", "saved 20 Feb 2025"]


def test_the_strip_shows_up_to_eight_stored_colours() -> None:
    hexes = ["red", "green", "blue", "violet", "teal", "amber", "magenta", "gold"]
    xy = {**_XY, "magenta": [0.38, 0.16], "gold": [0.5, 0.45]}
    lts = [model.Light(**{**_light({"on": True, "bri": 200, "xy": [0.3, 0.3], "colormode": "xy"}).__dict__,
                          "id": str(i)}) for i in range(1, 11)]
    sc = model.Scene(bid=B, id="s", name="x", type="GroupScene", group=None, lights=lts, owner="", locked=False,
                     stored={lt.id: {"on": True, "bri": 200, "xy": xy[hexes[i % 8]]} for i, lt in enumerate(lts)})
    assert len(sc.bands or []) == 8
    tok = model.Paint().bands(sc.bands)
    assert tok != "p-none" and model.paint_css([tok.replace("-", "", 1)]).count("%") >= 16  # all 8 bands painted


@pytest.mark.parametrize("path", ["/", "/room/middle/83", "/room/middle/85", "/room/middle/86", "/scenes",
                                  "/devices/middle/light/8"])
def test_no_page_prints_colour_words_under_a_scene(offline: TestClient, path: str) -> None:
    r = offline.get(path)
    assert r.status_code == 200
    page = r.text
    cues = re.findall(r'<div class="cue">([^<]*)</div>', page)
    chips = re.findall(r'class="sdot [^"]*"></span>[^<]*<small> · ([^<]*)</small>', page)
    assert not [x for x in cues + chips if _WORDS.search(x)], (cues, chips)


def test_unread_same_name_ties_get_a_copy_number_not_a_claimed_difference() -> None:
    """Unread, same lights, same save date -> "copy 1" / "copy 2", never "version"."""
    cards = _pair(None, None)  # type: ignore[arg-type]
    assert [c.cue for c in cards] == ["copy 1", "copy 2"]


def test_a_row_read_before_the_latest_edit_is_unread() -> None:
    """Build_house checks the row's stamp against the listing, so an edit seen by the
    listing poll unpaints the card before the scene pass re-reads it."""
    class View:
        def __init__(self, rows: dict[str, dict[str, Any]]) -> None:
            self.rows = rows

        def bridge_ids(self) -> list[str]:
            return [B]

        def bridge_meta(self, bid: str) -> dict[str, Any]:
            return {"name": "Middle", "reachable": True}

        def items(self, bid: str, cls: str) -> list[tuple[str, dict[str, Any]]]:
            return list(self.rows.get(cls, {}).items())

        def our_key_tokens(self, bid: str) -> set[str]:
            return set()

    scene = {"name": "Relax", "lights": ["1"], "lastupdated": "2026-02-02T00:00:00", "version": 2}
    row = {"stamp": scenestates.scene_stamp({**scene, "lastupdated": "2026-01-01T00:00:00"}),
           "lightstates": {"1": {"on": True, "bri": 9, "ct": 370}}}
    rows = {"lights": {"1": {"name": "a", "type": "Extended color light", "state": {"on": True, "bri": 9}}},
            "scenes": {"s": scene}, model.SCENE_STATES: {"s": row}}
    house = model.build_house(View(rows))  # type: ignore[arg-type]
    assert house.bridges[0].scenes[0].stored is None
    row["stamp"] = scenestates.scene_stamp(scene)
    assert model.build_house(View(rows)).bridges[0].scenes[0].stored is not None  # type: ignore[arg-type]


def test_now_is_not_claimed_when_the_scene_is_not_read() -> None:
    sc = model.Scene(bid=B, id="s", name="x", type="GroupScene", group=None, lights=[_light({"on": False})],
                     owner="", locked=False, stored=None)
    assert sc.now is False


# ---------------------------------------------------------------- the cache: budget, staleness, zero per page

class _Reader:
    """`fail`: the bridge cannot be reached (what the client raises on a connection error). `bad`: scene ids whose
    own read fails the way the client fails them: an error envelope, a non-JSON reply, a 404, a malformed body."""

    def __init__(self, bodies: dict[str, Any], bad: Mapping[str, BaseException] | None = None) -> None:
        self.bodies, self.fail, self.bad = bodies, False, dict(bad or {})
        self.gets: list[str] = []

    def get_class(self, cls: str) -> dict[str, Any]:
        self.gets.append(cls)
        if self.fail:
            raise bclient._read_error(B, "v1 GET", "ConnectError errno=61")
        sid = cls.split("/", 1)[1]
        if sid in self.bad:
            raise self.bad[sid]
        return self.bodies[sid]  # type: ignore[no-any-return]


def _listing(n: int) -> dict[str, Any]:
    return {f"s{i}": {"name": f"s{i}", "lights": ["1"], "lastupdated": "2026-01-01T00:00:00", "version": 2}
            for i in range(n)}


def test_fill_reads_each_scene_once_within_budget_and_rereads_only_what_changed(tmp_path: Path) -> None:
    c = ResourceCache(tmp_path / "c.db")
    scenes = _listing(5)
    c.rebuild(B, {"scenes": scenes}, classes=("scenes",))
    r = _Reader({sid: {**b, "lightstates": {"1": {"on": True, "bri": 9}}} for sid, b in scenes.items()})
    assert scenestates.fill(r, c, B, budget=3) == 3
    assert scenestates.fill(r, c, B, budget=3) == 2
    assert scenestates.fill(r, c, B, budget=3) == 0  # warm: an unchanged house costs no request
    assert len(r.gets) == 5 and all(g.startswith("scenes/") for g in r.gets)
    scenes["s1"] = {**scenes["s1"], "lastupdated": "2026-02-02T00:00:00"}
    del scenes["s4"]
    c.rebuild(B, {"scenes": scenes}, classes=("scenes",))
    assert scenestates.fill(r, c, B, budget=3) == 1 and r.gets[-1] == "scenes/s1"
    assert sorted(sid for sid, _ in c.items(B, bcache.SCENE_STATES)) == ["s0", "s1", "s2", "s3"]
    # rows survive a poll's rebuild of the v1 classes and a restart
    c.rebuild(B, {"scenes": scenes}, classes=bcache.V1_CLASSES)
    c2 = ResourceCache(tmp_path / "c.db")
    c2.load_persisted()
    assert len(c2.items(B, bcache.SCENE_STATES)) == 4


def test_fill_stops_when_the_bridge_is_down_and_keeps_a_reply_without_lightstates(tmp_path: Path) -> None:
    c = ResourceCache(tmp_path / "c.db")
    c.rebuild(B, {"scenes": _listing(3)}, classes=("scenes",))
    r = _Reader({"s0": [{"error": {"type": 3}}], "s1": {}, "s2": {}})
    r.fail = True
    assert scenestates.fill(r, c, B) == 1 and c.items(B, bcache.SCENE_STATES) == []
    r.fail = False
    assert scenestates.fill(r, c, B) == 3
    assert all(row["lightstates"] is None for _, row in c.items(B, bcache.SCENE_STATES))
    assert scenestates.fill(r, c, B) == 0  # "read, nothing usable" is not re-read every pass


@pytest.mark.parametrize("bad", [
    bclient.BridgeError(f'{B}: [{{"error": {{"type": 3, "description": "resource not available"}}}}]'),
    bclient._read_error(B, "v1 GET", "invalid_json"),
    bclient._read_error(B, "v1 GET", "HTTP 404"),
    AttributeError("'list' object has no attribute 'get'"),  # a malformed reply the tokeniser trips on
], ids=["error-body", "non-json", "404", "malformed"])
def test_a_scene_whose_read_always_fails_does_not_starve_the_rest(tmp_path: Path, bad: BaseException) -> None:
    """The bad scene sits mid-list; every other scene fills, and it is backed off, not re-read
    every pass, until its back-off runs out or the scene is edited."""
    c = ResourceCache(tmp_path / "c.db")
    scenes = _listing(6)
    c.rebuild(B, {"scenes": scenes}, classes=("scenes",))
    r = _Reader({sid: {"lightstates": {"1": {"on": True, "bri": 9}}} for sid in scenes}, bad={"s2": bad})
    t = [1000.0]
    misses: dict[str, scenestates.Miss] = {}
    for _ in range(3):
        scenestates.fill(r, c, B, budget=2, misses=misses, clock=lambda: t[0])
    assert sorted(sid for sid, _ in c.items(B, bcache.SCENE_STATES)) == ["s0", "s1", "s3", "s4", "s5"]
    assert r.gets.count("scenes/s2") == 1 and misses["s2"].fails == 1
    t[0] += scenestates.MISS_BACKOFF_S - 1
    assert scenestates.fill(r, c, B, misses=misses, clock=lambda: t[0]) == 0  # still backed off: no request
    t[0] += 2
    assert scenestates.fill(r, c, B, misses=misses, clock=lambda: t[0]) == 1 and misses["s2"].fails == 2
    assert misses["s2"].until == t[0] + 2 * scenestates.MISS_BACKOFF_S  # doubles
    for _ in range(20):
        misses["s2"] = scenestates.Miss(misses["s2"].stamp, misses["s2"].fails, 0.0)
        scenestates.fill(r, c, B, misses=misses, clock=lambda: t[0])
    assert misses["s2"].until - t[0] == scenestates.MISS_BACKOFF_MAX_S  # bounded
    # the scene is edited and now reads: tried at once, filled, forgotten
    scenes["s2"] = {**scenes["s2"], "lastupdated": "2026-03-03T00:00:00"}
    c.rebuild(B, {"scenes": scenes}, classes=("scenes",))
    del r.bad["s2"]
    assert scenestates.fill(r, c, B, misses=misses, clock=lambda: t[0]) == 1
    assert "s2" not in misses and len(c.items(B, bcache.SCENE_STATES)) == 6


def test_a_bridge_wide_failure_still_ends_the_pass(tmp_path: Path) -> None:
    c = ResourceCache(tmp_path / "c.db")
    c.rebuild(B, {"scenes": _listing(4)}, classes=("scenes",))
    for err in (bclient._read_error(B, "v1 GET", "ConnectTimeout"), bclient._read_error(B, "v1 GET", "HTTP 503"),
                bclient.PinError(f"{B}: TLS verification failed")):
        r = _Reader({}, bad={f"s{i}": err for i in range(4)})
        misses: dict[str, scenestates.Miss] = {}
        assert scenestates.fill(r, c, B, misses=misses) == 1 and misses == {}, err


def test_the_poller_remembers_a_failing_scene_between_passes(tmp_path: Path) -> None:
    from hue_bridge_ui.bridge.poll import Poller
    c = ResourceCache(tmp_path / "c.db")
    c.rebuild(B, {"scenes": _listing(3)}, classes=("scenes",))
    r = _Reader({sid: {} for sid in ("s0", "s2")}, bad={"s1": bclient.BridgeError("error body")})
    r.bridge_id, r.ip = B, "127.0.0.1"  # type: ignore[attr-defined]
    p = Poller(r, c, clock=lambda: 50.0)  # type: ignore[arg-type]
    assert p.scene_pass() == 3 and p.scene_pass() == 0  # 30 s later: the failed scene is not re-read


@pytest.fixture
def live(wrig: WRig, tmp_path: Path) -> Iterator[tuple[TestClient, Runtime, WRig]]:
    wrig.fb.lightstates.update(json.loads(LS_FILE.read_text()))
    secret = secrets.token_urlsafe(32)
    (tmp_path / "secret").write_text(secret)
    env = {"HUE_BRIDGE_UI_BRIDGES": f"{B}@127.0.0.1:{wrig.port}", f"HUE_BRIDGE_UI_KEYFILE_{B}": str(wrig.keyfile),
           "HUE_BRIDGE_UI_CA": str(wrig.pki.ca), "HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"),
           "HUE_BRIDGE_UI_DB": str(tmp_path / "d.db"), "HUE_BRIDGE_UI_SSE": "0", "HUE_BRIDGE_UI_ALLOWED_HOSTS": "ui.example"}
    rt = Runtime(load({**HOUSE_ENV, **env}))
    rt.start_live(threads=False)
    c = TestClient(build_app(rt), base_url="https://ui.example",
                   headers={"x-hue-bridge-ui-secret": secret, "x-hue-bridge-ui-principal": "ace"})
    try:
        yield c, rt, wrig
    finally:
        c.close()
        rt.close()


def test_a_room_page_makes_no_bridge_request_and_the_poll_thread_warms_the_cache(
        live: tuple[TestClient, Runtime, WRig]) -> None:
    c, rt, rig = live
    before = len(rig.fb.calls)
    page = c.get("/room/middle/85").text
    assert len(rig.fb.calls) == before  # page load: 0 bridge requests
    assert all(sw == "p-none" for _, sw, *_ in _cards(page))  # not read yet: labelled, not guessed
    passes: list[int] = []
    while (n := rt.pollers[B].scene_pass()) and len(passes) < 10:
        passes.append(n)
    assert passes == [40, 40, 16]  # 95 scenes + 1 v2 palette list, 40 GETs a pass, then 0
    gets = [p for m, p in rig.fb.calls[before:] if m == "GET"]
    assert len(gets) == 96 and gets.count("/clip/v2/resource/scene") == 1
    assert all(re.fullmatch(r"/api/[^/]+/scenes/[^/]+", p) for p in gets if p != "/clip/v2/resource/scene")
    before = len(rig.fb.calls)
    page = c.get("/room/middle/85").text
    assert len(rig.fb.calls) == before
    assert len({sw for _, sw, *_ in _cards(page)}) >= 14


# ---------------------------------------------------------------- band floor

def _stops(tok: str) -> list[tuple[float, float]]:
    """(start, end) percent of each band in the strip rule `paint_css` writes for `tok`."""
    rule = model.paint_css(["p" + tok]).split("linear-gradient(90deg,", 1)[1]
    return [(float(a), float(z)) for a, z in re.findall(r"#[0-9a-f]{6} ([\d.]+)% ([\d.]+)%", rule)]


def test_band_floor_constant() -> None:
    assert model.BAND_FLOOR_PCT == 12


def test_one_light_in_nine_gets_the_floor() -> None:
    """Living Room Ifk: 8 lights one colour, 1 another: 88 % and 12 %, not 88.89 % and 11.11 %."""
    assert model.band_widths([8, 1]) == pytest.approx([88, 12])
    assert _stops("ffb46a98ffffff91") == [(0.0, 88.0), (88.0, 100.0)]


def test_two_small_bands_lift_off_the_big_one_in_order() -> None:
    w = model.band_widths([14, 1, 1])  # shares 87.5 / 6.25 / 6.25
    assert w == pytest.approx([76, 12, 12])
    assert model.band_widths([1, 14, 1]) == pytest.approx([12, 76, 12])  # order kept


def test_lift_comes_off_the_wide_bands_in_proportion() -> None:
    w = model.band_widths([6, 3, 1])  # shares 60 / 30 / 10: the 2 points come off 60 and 30 as 2:1
    assert w == pytest.approx([60 - 4 / 3, 30 - 2 / 3, 12])


def test_a_band_squeezed_under_the_floor_is_floored_too() -> None:
    # shares 64.3 / 14.3 / 7.1 x 3: flooring the three 1s leaves 64 for 9:2, which puts the 2 at 11.6, so it
    # is floored as well and the 9 takes the rest
    assert model.band_widths([9, 2, 1, 1, 1]) == pytest.approx([52, 12, 12, 12, 12])


@pytest.mark.parametrize("counts", [[1], [2, 1], [9, 1, 1], [5, 4, 3, 2, 1], [9, 9, 1, 1, 1, 1, 1, 1],
                                    [1, 1, 1, 1, 1, 1, 1, 1], [3] * 8, [9] + [1] * 7, [7, 7]])
def test_widths_sum_to_100_and_respect_the_floor(counts: list[int]) -> None:
    w = model.band_widths(counts)
    assert len(w) == len(counts) and sum(w) == pytest.approx(100)
    assert min(w) >= model.BAND_FLOOR_PCT - 1e-9
    tok = "".join(f"ff00{i:02x}9{n}" for i, n in enumerate(counts))
    st = _stops(tok)
    assert st[0][0] == 0 and st[-1][1] == 100 and all(a[1] == b[0] for a, b in zip(st, st[1:]))


@pytest.mark.parametrize("k", [9, 12, 16])
def test_nine_or_more_bands_are_equal(k: int) -> None:
    assert model.band_widths([9] + [1] * (k - 1)) == pytest.approx([100 / k] * k)


def test_one_band_is_the_whole_strip() -> None:
    assert model.band_widths([5]) == [100.0]
    assert _stops("ff000095") == [(0.0, 100.0)]
