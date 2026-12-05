"""A scene card paints its scene FAMILY's colours: every room's copy of one iConnectHue scene samples one gradient once
per light, so a 3-light room's copy stores 3 of the scene's colours.

Sam 2026-11-22 07:19, on /room/front/82 (Living Room, 3 lights): "hushed purples and pink blossoms have more colors
than those 3". His iConnectHue swatches: Hushed Purples 7, Ember Reds 4.

Shapes are the real captured, tokenised ones in `tests/fixtures/house-a` (the same layout a GET-only read of
all four bridges showed on 2026-11-22): every copy of one scene has the same name and the same 8-hex appdata prefix on
every bridge (Hushed Purples `E52C2E6E_AB5<room>...`, Pink Blossoms `E0B3E08F_...`, Ember Reds `CDBBF7FB_...`) and the
copies' colours lie on one line in xy. Bridges without a v1 light-state file get one derived from the same dump's v2
actions (`test_scene_palettes.v1_lightstates`); nothing here is invented.
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hue_bridge_ui.config import load
from hue_bridge_ui.runtime import Runtime, build_app
from hue_bridge_ui.web import model
from tests._fixtures import FIXTURES, HOUSE_ENV
from tests.web.test_scene_palettes import _v1, _v2, v1_lightstates

FRONT = "192.0.2.122"
# a scene card: strip classes, the room's own ticks (when the strip paints the family), name, meta line
CARD = re.compile(r'<div class="scard[^"]*"><div class="sw ([^"]+)">(?:<i class="own ([^"]+)"[^>]*></i>)?</div>'
                  r'.*?<div class="t">([^<]*)</div>(?:<div class="cue">[^<]*</div>)?\s*<div class="n">([^<]*)</div>', re.S)


@pytest.fixture(scope="module")
def house(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[TestClient, Runtime]]:
    root = tmp_path_factory.mktemp("fam")
    for d in FIXTURES.iterdir():
        if d.is_dir():
            shutil.copytree(d, root / d.name)
            if not (root / d.name / "v1_scene_lightstates.json").exists():
                (root / d.name / "v1_scene_lightstates.json").write_text(json.dumps(v1_lightstates(d.name)))
    secret = secrets.token_urlsafe(32)
    (root / "secret").write_text(secret)
    settings = load({**HOUSE_ENV, "HUE_BRIDGE_UI_SECRET_FILE": str(root / "secret"), "HUE_BRIDGE_UI_DB": str(root / "d.db")}, offline=root)
    with Runtime(settings) as rt:
        rt.start_offline(root)
        with TestClient(build_app(rt), base_url="http://ui.example",
                        headers={"x-hue-bridge-ui-secret": secret, "x-hue-bridge-ui-principal": "ace"}) as c:
            yield c, rt


def _n(tok: str | None) -> int:
    assert tok and tok.startswith("p-") and len(tok[2:]) % 8 == 0, tok
    return len(tok[2:]) // 8


def _living_room(c: TestClient) -> dict[str, tuple[str, str | None, str]]:
    return {m.group(3).replace("\u2060", ""): (m.group(1), m.group(2), m.group(4))
            for m in CARD.finditer(c.get("/room/front/82").text)}


def _scenes(rt: Runtime, name: str) -> list[model.Scene]:
    return [sc for b in model.build_house(rt).bridges for sc in b.scenes if sc.name == name]


def _in(scs: list[model.Scene], room: str) -> model.Scene:
    (sc,) = [s for s in scs if s.group is not None and s.group.name == room]
    return sc


def test_the_fixture_ties_copies_by_name_and_appdata_prefix_on_every_bridge() -> None:
    """The premise, on the captured dump: one prefix per scene name, on all four bridges, and Hue-app scenes
    (`<5 chars>_r<room>`) carry none."""
    seen: dict[str, set[str]] = {}
    for ip in ("192.0.2.122", "192.0.2.193", "192.0.2.93", "192.0.2.201"):
        for s in _v1(ip)["scenes"].values():
            if s["name"] in ("Hushed Purples", "Pink Blossoms", "Ember Reds"):
                seen.setdefault(s["name"], set()).add(s["appdata"]["data"][:8])
    assert seen == {"Hushed Purples": {"E52C2E6E"}, "Pink Blossoms": {"E0B3E08F"}, "Ember Reds": {"CDBBF7FB"}}
    relax = model.Scene(bid="b", id="s", name="Relax", type="GroupScene", group=None, lights=[], owner="",
                        locked=False, body={"appdata": {"version": 1, "data": "Rp8Hf_r87"}})
    assert relax.family_key is None


def test_living_room_mystic_purples_paints_the_families_8_colours_not_its_own_3(
        house: tuple[TestClient, Runtime]) -> None:
    """Living Room's copy stores 3 lights at 3 colours (on main: 3 bands). The family's richest source is Front
    House's stored v2 palette of 8; the strip paints those 8 in palette order, the ticks under it the room's 3."""
    c, rt = house
    sw, own, meta = _living_room(c)["Hushed Purples"]
    assert _n(sw) == 8 and _n(own) == 3
    assert meta.startswith("3 lights")
    scs = _scenes(rt, "Hushed Purples")
    pal = _in(scs, "Front House").palette
    assert pal is not None and len(pal) == 8
    fam = _in(scs, "Living Room").family
    assert fam is not None
    assert [bd.rgb for bd in fam] == [bd.rgb for bd in (model._palette_band(e) for e in pal) if bd is not None]


def test_home_chips_show_the_colours_they_recall_not_the_family(house: tuple[TestClient, Runtime]) -> None:
    """A home tile's chip recalls this room's copy and carries no own-colour ticks, so it paints the copy's own
    stored colours: Living Room's Hushed Purples chip shows 3, while its card shows 8."""
    c, rt = house
    lr = _in(_scenes(rt, "Hushed Purples"), "Living Room")
    chips = re.findall(r'data-s="' + re.escape(lr.id) + r'"[^>]*aria-label="Recall Hushed Purples[^"]*">'
                       r'<span class="sdot ([^"]+)">', c.get("/").text)
    assert chips and all(_n(tok) == 3 for tok in chips), chips
    assert _n(_living_room(c)["Hushed Purples"][0]) == 8


def test_fiery_reds_comes_out_as_the_4_swatches_iconnecthue_shows(house: tuple[TestClient, Runtime]) -> None:
    """Mid Room's (and Sam's Bathroom's) stored palette of 4 is the family's richest: the 16-light Front House copy's
    colours merge to 3 along the gradient. 4 is what the app shows."""
    c, rt = house
    sw, own, _ = _living_room(c)["Ember Reds"]
    assert _n(sw) == 4 and _n(own) == 3
    fam = _in(_scenes(rt, "Ember Reds"), "Living Room").family
    mid = _in(_scenes(rt, "Ember Reds"), "Mid Room").palette
    assert fam is not None and mid is not None
    assert [bd.rgb for bd in fam] == [bd.rgb for bd in (model._palette_band(e) for e in mid) if bd is not None]


def test_pink_elegance_with_no_rich_palette_takes_the_largest_copys_lights_merged(
        house: tuple[TestClient, Runtime]) -> None:
    """Pink Blossoms stores a palette only in Pendants (2 colours): the per-light colours of the 16-light Front House
    copy win, ordered along the gradient and merged at `_FAMILY_XY`."""
    c, rt = house
    scs = _scenes(rt, "Pink Blossoms")
    big = _in(scs, "Front House")
    pts = [(float(s["xy"][0]), float(s["xy"][1])) for s in big.states or () if "xy" in s]
    assert len(pts) == 16
    want = model._gradient_bands(pts)
    assert 3 < len(want) < 16
    sw, own, _ = _living_room(c)["Pink Blossoms"]
    assert _n(sw) == len(want) and _n(own) == 3
    fam = _in(scs, "Living Room").family
    assert fam is not None and [bd.rgb for bd in fam] == [bd.rgb for bd in want]


def test_gradient_bands_order_from_the_larger_x_end_and_merge_neighbours() -> None:
    pts = [(0.2, 0.07), (0.33, 0.13), (0.205, 0.072), (0.25, 0.09)]
    got = model._gradient_bands(pts)
    rgb = model.light_rgb
    assert [bd.rgb for bd in got] == [rgb({"xy": [0.33, 0.13]}), rgb({"xy": [0.25, 0.09]}),
                                      rgb({"xy": [0.2025, 0.071]})]


def test_a_copy_that_stores_at_least_as_many_colours_keeps_its_own_strip(house: tuple[TestClient, Runtime]) -> None:
    """Front House's Ember Reds stores 16 colours; the family's 4 would hide 12 of them. It keeps its own, no ticks."""
    c, rt = house
    fh = _in(_scenes(rt, "Ember Reds"), "Front House")
    assert fh.family is None and fh.bands is not None and len(fh.bands) == 16
    page = c.get("/room/front/90").text
    fiery = [m for m in CARD.finditer(page) if m.group(3) == "Ember Reds"]
    assert fiery and all(m.group(2) is None for m in fiery)


def test_a_family_spans_bridges(house: tuple[TestClient, Runtime]) -> None:
    """Middle has one Hushed Purples (Patio & Entryway, 2 lights): its family is the house's, Front's palette of 8."""
    _, rt = house
    (porch,) = [sc for sc in _scenes(rt, "Hushed Purples") if sc.bid == "EC5EEDFFFEAF55DC"]
    assert porch.family is not None and len(porch.family) == 8


def test_now_compares_the_rooms_own_stored_colours_never_the_family(house: tuple[TestClient, Runtime]) -> None:
    """Living Room's lights at exactly what ITS copy stores: Now. At a family colour the copy does not store: no Now."""
    _, rt = house
    sc = _in(_scenes(rt, "Hushed Purples"), "Living Room")
    assert sc.family is not None and sc.states is not None

    def lit(xy_of: dict[str, list[float]]) -> model.Scene:
        lights = []
        for lt, st in zip(sc.lights, sc.states or (), strict=True):
            state = {**lt.state, "on": True, "bri": st.get("bri", 254), "colormode": "xy", "xy": xy_of[lt.id],
                     "reachable": True}
            lights.append(model.Light(**{**lt.__dict__, "on": True, "bri": state["bri"], "reachable": True,
                                         "state": state}))
        return model.Scene(**{**sc.__dict__, "lights": lights})

    own = {lt.id: list(st["xy"]) for lt, st in zip(sc.lights, sc.states or (), strict=True)}
    assert lit(own).now
    fam_xy = [e["xy"] for e in _in(_scenes(rt, "Hushed Purples"), "Front House").palette or () if "xy" in e]
    stored = [tuple(v) for v in own.values()]
    other = next(xy for xy in fam_xy if all(abs(xy[0] - s[0]) + abs(xy[1] - s[1]) > 0.02 for s in stored))
    assert not lit({k: list(other) for k in own}).now


def test_hyphenated_titles_wrap_at_the_space_and_short_cards_do_not_stretch(house: tuple[TestClient, Runtime]) -> None:
    """Leftovers: "Rainbow Mix-Animation" broke after "Mix-"; a card beside a tall one stretched to its height."""
    c, _ = house
    page = c.get("/room/front/82").text
    assert '<div class="t">Rainbow Mix-\u2060Animation</div>' in page
    css = (Path(model.__file__).parent / "static" / "style.css").read_text()
    (grid,) = re.findall(r"\.scenegrid\{[^}]*\}", css)
    assert "columns:" in grid and "display:grid" not in grid  # cards flow down columns: none stretched to a row
    assert re.search(r"\.scenegrid>\*\{[^}]*break-inside:avoid", css)


def test_v2_dump_shapes_the_tests_rest_on() -> None:
    """Front House's Hushed Purples v2 palette holds 8 colours; Living Room's 3 (the card's live read)."""
    rows = {(s["metadata"]["name"], len(s.get("actions", []))): s for s in _v2(FRONT) if s.get("type") == "scene"}
    assert len(rows[("Hushed Purples", 16)]["palette"]["color"]) == 8
    assert len(rows[("Hushed Purples", 3)]["palette"]["color"]) == 3
