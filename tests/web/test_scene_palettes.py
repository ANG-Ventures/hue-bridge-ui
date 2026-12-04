"""Scene strips carry every colour a scene holds, v2 palettes included, and an iConnectHue animation is one card
.

Shapes are the real captured, tokenised ones in `tests/fixtures/house-a`: the v2 dump (`v2_all.json`)
holds every scene's per-light `actions` and its `palette`. Front (Front) and Backyard (Backyard) have no v1 light-state
file, so `_house` derives one from the same dump's v2 actions (per light: on, brightness, xy or mirek) in a copy of
the fixture; nothing here is invented.

Live facts these rest on (GET-only reads of the four bridges, 2026-11-22, see the PR):
* iConnectHue stores an animation as 8 same-name "<name>-Animation" scenes per room, one per step; appdata
  `<8 hex>_<...>` names the step, the same 8 prefixes in every room. Its rule chain
  `XFDani[<group>][<lane>]...` recalls step N's scene on the group when the step sensor `...sn:step` reads N.
* Over the 8 steps, a room's first light walks through the 8 rainbow hues (Living Room: 288, 2, 19, 54, 112, 184,
  240, 257 degrees).
"""

from __future__ import annotations

import json
import re
import secrets
import shutil
from collections.abc import Iterator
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
from hue_bridge_ui.web.colour import light_rgb
from tests._fixtures import FIXTURES, HOUSE_ENV

FRONT, BACKYARD = "192.0.2.122", "192.0.2.193"
B = "EC5EEDFFFE1475F8"
CARD = re.compile(r'<div class="scard([^"]*)"><div class="sw ([^"]+)">(?:<i class="own [^>]*></i>)?</div>.*?<div class="t">([^<]*)</div>'
                  r'(?:<div class="cue">([^<]*)</div>)?\s*<div class="n">([^<]*)</div>(.*?)<a class="edit"', re.S)
# the 8 step prefixes in step order: the prefixes of the scenes Front's chains RECALL at step 1..8 (rule 77
# `XFDani[90][1]rl:start` recalls 6BC75E96), not the prefixes in the rules' names
STEPS = ["6BC75E96", "F63768FA", "0BBB1979", "01EA01B6", "3B442880", "6A0FEA5D", "BBEB0BC6", "F53D336D"]


def _v2(ip: str) -> list[dict[str, Any]]:
    d = json.loads((FIXTURES / ip / "v2_all.json").read_text())
    return d["data"] if isinstance(d, dict) else d  # type: ignore[no-any-return]


def _v1(ip: str) -> dict[str, Any]:
    return json.loads((FIXTURES / ip / "v1_full.json").read_text())  # type: ignore[no-any-return]


def v1_lightstates(ip: str) -> dict[str, dict[str, dict[str, Any]]]:
    """`{v1 scene id: {v1 light id: state}}` from the dump's v2 actions."""
    data = _v2(ip)
    lid = {r["id"]: r["id_v1"].rsplit("/", 1)[1] for r in data if r.get("type") == "light" and r.get("id_v1")}
    out: dict[str, dict[str, dict[str, Any]]] = {}
    for s in data:
        if s.get("type") != "scene" or not s.get("id_v1"):
            continue
        row: dict[str, dict[str, Any]] = {}
        for a in s.get("actions", []):
            light, act = lid.get(a["target"]["rid"]), a["action"]
            if light is None:
                continue
            st: dict[str, Any] = {}
            if "on" in act:
                st["on"] = act["on"]["on"]
            if "dimming" in act:
                st["bri"] = max(1, round(act["dimming"]["brightness"] * 254 / 100))
            if "color" in act:
                st["xy"] = [act["color"]["xy"]["x"], act["color"]["xy"]["y"]]
            elif "color_temperature" in act and act["color_temperature"].get("mirek"):
                st["ct"] = act["color_temperature"]["mirek"]
            row[light] = st
        out[s["id_v1"].rsplit("/", 1)[1]] = row
    return out


@pytest.fixture(scope="module")
def house(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[TestClient, Runtime]]:
    root = tmp_path_factory.mktemp("fx")
    for d in FIXTURES.iterdir():
        if d.is_dir():
            shutil.copytree(d, root / d.name)
    for ip in (FRONT, BACKYARD):
        (root / ip / "v1_scene_lightstates.json").write_text(json.dumps(v1_lightstates(ip)))
    secret = secrets.token_urlsafe(32)
    (root / "secret").write_text(secret)
    settings = load({**HOUSE_ENV, "HUE_BRIDGE_UI_SECRET_FILE": str(root / "secret"), "HUE_BRIDGE_UI_DB": str(root / "d.db")}, offline=root)
    with Runtime(settings) as rt:
        rt.start_offline(root)
        with TestClient(build_app(rt), base_url="http://ui.example",
                        headers={"x-hue-bridge-ui-secret": secret, "x-hue-bridge-ui-principal": "ace"}) as c:
            yield c, rt


def _cards(html: str) -> list[tuple[str, str, str, str]]:
    """(strip class, name, meta line, what follows the meta up to Edit)."""
    return [(m.group(2), m.group(3).replace("\u2060", ""), m.group(5), m.group(6)) for m in CARD.finditer(html)]


def _nbands(tok: str) -> int:
    assert tok.startswith("p-") and len(tok[2:]) % 8 == 0, tok
    return len(tok[2:]) // 8


def _scene(rt: Runtime, sid: str) -> model.Scene:
    return next(sc for b in model.build_house(rt).bridges for sc in b.scenes if sc.id == sid)


# ---------------------------------------------------------------- 1. no silent cut at 8

def test_a_16_light_rainbow_mix_animation_step_paints_all_16_colours(house: tuple[TestClient, Runtime]) -> None:
    """Front House (front/90), step 6 of Rainbow Mix-Animation: 16 lights, 16 distinct colours. On main the strip
    kept 8 (`_MAX_BANDS = 8`)."""
    _, rt = house
    sc = _scene(rt, "gLgmSg6aMXjVVikZ")
    assert sc.name == "Rainbow Mix-Animation" and len(sc.lights) == 16
    bands = sc.bands
    assert bands is not None and len(bands) == 16 and sc.more == 0
    tok = model.Paint().bands(bands)
    css = model.paint_css([tok.replace("-", "", 1)])
    assert css.count("%,") + 1 >= 16 and f".{tok}{{" in css  # the grammar takes 16 bands; the rule is emitted


def test_rainbow_mix_on_16_lights_shows_all_16_colours(house: tuple[TestClient, Runtime]) -> None:
    c, _ = house
    (sw, _, n, _), = [x for x in _cards(c.get("/room/front/90").text) if x[1] == "Rainbow Mix"]
    assert _nbands(sw) == 16 and "+" not in n  # on main: 8


def test_past_the_cap_the_card_says_how_many_are_left_out() -> None:
    lt = model.Light(bid=B, id="1", name="a", product="", type="Extended color light", on=True, bri=254,
                     reachable=True, plug=False, state={}, rgb=(1, 1, 1),
                     body={"capabilities": {"control": {"colorgamut": []}}})
    lights = [model.Light(**{**lt.__dict__, "id": str(i), "rooms": []}) for i in range(20)]
    stored = {str(i): {"on": True, "bri": 254, "xy": [0.15 + i * 0.025, 0.06 + i * 0.025]} for i in range(20)}
    sc = model.Scene(bid=B, id="s", name="x", type="GroupScene", group=None, lights=lights, owner="", locked=False,
                     stored=stored)
    every = sc._all_bands()
    assert every is not None and len(every) > 16
    assert sc.bands is not None and len(sc.bands) == model._MAX_BANDS == 16 and sc.more == len(every) - 16


# ---------------------------------------------------------------- 2. palettes

def test_a_palette_only_rainbow_paints_the_prism_effect_it_stores(house: tuple[TestClient, Runtime]) -> None:
    """Backyard Up's "Rainbow" (backyard/82, 11 lights): every light stores on + 100 % and no colour, the v2 palette
    holds no colour either, only the bridge's `prism` effect (live 2026-11-22: all 11 "Rainbow" scenes in the
    house are this shape). The strip is the prism's colour wheel and the words say so; no "keeps its colour"."""
    c, rt = house
    (s2,) = [s for s in _v2(BACKYARD) if s.get("type") == "scene" and s["metadata"]["name"] == "Rainbow"
             and len(s.get("actions", [])) == 11]
    assert not any("color" in a["action"] for a in s2["actions"])
    assert scenestates.palette_of(s2) == [{"effect": "prism"}]
    sc = _scene(rt, s2["id_v1"].rsplit("/", 1)[1])
    bands = sc.bands
    assert bands == model._PRISM and sc.words == "prism effect"
    (sw, _, n, _), = [x for x in _cards(c.get("/room/backyard/82").text) if x[1] == "Rainbow"]
    assert _nbands(sw) == 8 and "not read" not in n


def test_a_palette_only_white_scene_paints_its_palette_white() -> None:
    """Middle's "Read" on 9 lights (fixture QnnEiPVZtvzksvTb): actions carry on/brightness only, the palette one
    colour-temperature entry. The strip is that white, not a hatch."""
    (s2,) = [s for s in _v2("192.0.2.201") if s.get("id_v1") == "/scenes/QnnEiPVZtvzksvTb"]
    pal = scenestates.palette_of(s2)
    assert pal and all("ct" in e or "xy" in e for e in pal)
    lt = model.Light(bid=B, id="1", name="a", product="", type="Extended color light", on=True, bri=254,
                     reachable=True, plug=False, state={}, rgb=(1, 1, 1),
                     body={"capabilities": {"control": {"colorgamut": [], "ct": {"min": 153, "max": 500}}}})
    sc = model.Scene(bid=B, id="s", name="Read", type="GroupScene", group=None, lights=[lt], owner="", locked=False,
                     stored={"1": {"on": True, "bri": 254}}, palette=pal)
    bands = sc.bands
    assert bands is not None and not any(bd.keep for bd in bands) and len(bands) == len(pal)
    assert "keep" not in sc.words


def test_palette_and_actions_combine_light_colours_first_then_new_palette_colours(
        house: tuple[TestClient, Runtime]) -> None:
    """Front House "Hubmos Purples" (front/90): 16 lights at 15 colours plus an 8-entry palette. The strip keeps
    the lights' bands (width by light count) and adds each palette colour no band already paints, one light wide."""
    _, rt = house
    (s2,) = [s for s in _v2(FRONT) if s.get("type") == "scene" and s["metadata"]["name"] == "Hubmos Purples"
             and len(s.get("actions", [])) == 16]
    sc = _scene(rt, s2["id_v1"].rsplit("/", 1)[1])
    assert sc.palette and sc.states is not None
    light_only = model.Scene(**{**sc.__dict__, "palette": None})
    lb, allb = light_only._all_bands(), sc._all_bands()
    assert lb is not None and allb is not None
    assert allb[:len(lb)] == lb  # the lights' bands, unchanged, first
    added = allb[len(lb):]
    pal = [b for b in (model._palette_band(e) for e in sc.palette) if b is not None]
    assert all(bd.n == 1 for bd in added)
    assert all(any(model._near(p, bd) for bd in allb) for p in pal)  # every palette colour is on the strip
    assert all(not any(model._near(a, bd) for bd in lb) for a in added)  # and only new ones were added


def test_palette_entries_map_colour_ct_and_dimming() -> None:
    s = {"palette": {"color": [{"color": {"xy": {"x": 0.6, "y": 0.3}}, "dimming": {"brightness": 50.0}}],
                     "color_temperature": [{"color_temperature": {"mirek": 370}, "dimming": {"brightness": 100.0}}],
                     "dimming": [{"brightness": 10.0}], "effects": []}}
    assert scenestates.palette_of(s) == [{"xy": [0.6, 0.3], "bri": 127}, {"ct": 370, "bri": 254}, {"bri": 25}]
    assert scenestates.palette_of({"palette": {"color": [], "dimming": []}}) is None


# ---------------------------------------------------------------- the palette read: one GET, cached, backed off

class _Reader:
    def __init__(self, v2: list[dict[str, Any]]) -> None:
        self.v2 = v2
        self.gets: list[str] = []
        self.v2err: BaseException | None = None

    def get_class(self, cls: str) -> dict[str, Any]:
        self.gets.append(cls)
        return {"lightstates": {"1": {"on": True}}}

    def get_v2(self, rtype: str, rid: str | None = None) -> list[dict[str, Any]]:
        self.gets.append("v2:" + rtype)
        if self.v2err is not None:
            raise self.v2err
        return self.v2


def _listing(n: int) -> dict[str, Any]:
    return {f"s{i}": {"name": f"s{i}", "lights": ["1"], "lastupdated": "2026-01-01T00:00:00", "version": 2}
            for i in range(n)}


def _pal(sid: str) -> dict[str, Any]:
    return {"type": "scene", "id_v1": f"/scenes/{sid}",
            "palette": {"color": [{"color": {"xy": {"x": 0.6, "y": 0.3}}}]}}


def test_palettes_are_one_get_for_the_whole_bridge_then_cached(tmp_path: Path) -> None:
    c = ResourceCache(tmp_path / "c.db")
    scenes = _listing(3)
    c.rebuild(B, {"scenes": scenes}, classes=("scenes",))
    r = _Reader([_pal("s0")])
    assert scenestates.fill(r, c, B, budget=2) == 2  # the palette list counts against the budget
    assert r.gets == ["v2:scene", "scenes/s0"]
    rows = dict(c.items(B, bcache.SCENE_PALETTES))
    assert rows["s0"]["palette"] == [{"xy": [0.6, 0.3]}] and rows["s1"]["palette"] is None and len(rows) == 3
    scenestates.fill(r, c, B, budget=5)
    assert scenestates.fill(r, c, B, budget=5) == 0 and r.gets.count("v2:scene") == 1  # warm: no request
    scenes["s1"] = {**scenes["s1"], "lastupdated": "2026-02-02T00:00:00"}  # an edit: read again, once
    c.rebuild(B, {"scenes": scenes}, classes=("scenes",))
    scenestates.fill(r, c, B, budget=5)
    assert r.gets.count("v2:scene") == 2
    c2 = ResourceCache(tmp_path / "c.db")
    c2.load_persisted()
    assert len(c2.items(B, bcache.SCENE_PALETTES)) == 3


def test_a_failing_palette_read_backs_off_and_the_v1_reads_go_on(tmp_path: Path) -> None:
    c = ResourceCache(tmp_path / "c.db")
    c.rebuild(B, {"scenes": _listing(2)}, classes=("scenes",))
    r = _Reader([])
    r.v2err = bclient._read_error(B, "v2 GET scene", "HTTP 503")
    t = [100.0]
    misses: dict[str, scenestates.Miss] = {}
    assert scenestates.fill(r, c, B, misses=misses, clock=lambda: t[0]) == 3  # v2 + both scenes
    assert misses[scenestates.PALETTE_MISS].fails == 1
    assert scenestates.fill(r, c, B, misses=misses, clock=lambda: t[0]) == 0  # backed off, scenes warm
    t[0] += scenestates.MISS_BACKOFF_S + 1
    r.v2err = None
    assert scenestates.fill(r, c, B, misses=misses, clock=lambda: t[0]) == 1
    assert scenestates.PALETTE_MISS not in misses and len(c.items(B, bcache.SCENE_PALETTES)) == 2


def test_a_transport_failure_of_the_palette_read_ends_the_pass(tmp_path: Path) -> None:
    c = ResourceCache(tmp_path / "c.db")
    c.rebuild(B, {"scenes": _listing(2)}, classes=("scenes",))
    for err in (bclient._read_error(B, "v2 GET scene", "ConnectTimeout"), bclient.PinError(f"{B}: TLS")):
        r = _Reader([])
        r.v2err = err
        assert scenestates.fill(r, c, B) == 1 and r.gets == ["v2:scene"], err


def test_a_reader_without_v2_reads_no_palettes(tmp_path: Path) -> None:
    class V1Only:
        gets: list[str] = []

        def get_class(self, cls: str) -> dict[str, Any]:
            self.gets.append(cls)
            return {}
    c = ResourceCache(tmp_path / "c.db")
    c.rebuild(B, {"scenes": _listing(2)}, classes=("scenes",))
    assert scenestates.fill(V1Only(), c, B) == 2 and c.items(B, bcache.SCENE_PALETTES) == []


# ---------------------------------------------------------------- animations: one card, all steps

def test_rule_chains_number_the_steps_by_the_scene_they_recall() -> None:
    v1 = _v1(FRONT)
    steps, player = model.anim_steps(v1["rules"].values(), v1["scenes"])
    assert [p for p, _ in sorted(steps.items(), key=lambda kv: kv[1])] == STEPS
    assert set(player.values()) == {"81", "88", "89", "90", "93"}
    start = v1["rules"]["77"]  # XFDani[90][1]rl:start: iConnectHue's own first still
    sid = next(a["body"]["scene"] for a in start["actions"] if "scene" in a.get("body", {}))
    assert steps[v1["scenes"][sid]["appdata"]["data"][:8]] == 1


def test_front_house_card_recalls_the_scene_rl_start_recalls(house: tuple[TestClient, Runtime]) -> None:
    c, _ = house
    page = c.get("/room/front/90").text
    assert re.search(r'class="recall"[^>]*data-s="yVeWdFR1ceCGtbc6"', page)
    assert not re.search(r'class="recall"[^>]*data-s="sZeyzXi-e6t8-fFj"', page)  # step 8, not step 1


def test_foreign_light_scene_steps_reach_the_room_their_chain_plays_them_in(house: tuple[TestClient, Runtime]) -> None:
    """Backyard 82's chain recalls 8 foreign LightScenes (no v1 group, no Hue Bridge UI tag) on group 82: they are one
    animation card in that room, recalled through group 82."""
    c, _ = house
    page = c.get("/room/backyard/82").text
    anim = [x for x in _cards(page) if x[1] == "Rainbow Mix-Animation"]
    assert len(anim) == 1, [x[1] for x in _cards(page)]
    assert "tap shows step 1" in anim[0][2] and "player is on the bridge" in anim[0][2]
    assert re.search(r'class="recall"[^>]*data-s="Fm6LTMcjjyxMUyD"', page)


def _lt(i: str) -> model.Light:
    return model.Light(bid=B, id=i, name=i, product="", type="Extended color light", on=True, bri=254,
                       reachable=True, plug=False, state={}, rgb=(1, 1, 1), body={})


def _step(sid: str, prefix: str, order: str, xy: dict[str, list[float]]) -> model.Scene:
    lts = {i: _lt(i) for i in "12"}
    return model.Scene(bid=B, id=sid, name="R-Animation", type="GroupScene", group=None,
                       lights=[lts[i] for i in order], owner="", locked=False,
                       body={"appdata": {"data": f"{prefix}_CF51000"}},
                       stored={i: {"on": True, "bri": 254, "xy": v} for i, v in xy.items()})


def test_steps_listing_their_lights_in_another_order_are_one_animation() -> None:
    a = _step("a", "6BC75E96", "12", {"1": [0.6, 0.3], "2": [0.2, 0.1]})
    b = _step("b", "F63768FA", "21", {"1": [0.4, 0.5], "2": [0.3, 0.3]})
    (card,) = model.scene_cards([a, b])
    assert [st.id for st in card.steps] == ["a", "b"]
    bands = card.bands
    assert bands is not None  # the strip follows light 1 in both steps, whatever order step b lists it in
    assert [bd.rgb for bd in bands] == [light_rgb({"xy": [0.6, 0.3]}), light_rgb({"xy": [0.4, 0.5]})]


def test_without_a_chain_the_card_does_not_promise_step_1() -> None:
    a = _step("a", "F53D336D", "12", {"1": [0.6, 0.3], "2": [0.2, 0.1]})
    b = _step("b", "6BC75E96", "12", {"1": [0.4, 0.5], "2": [0.3, 0.3]})
    (card,) = model.scene_cards([a, b])
    assert card.first_step == "one step"
    a.step, b.step = 8, 1
    (card,) = model.scene_cards([a, b])
    assert card.steps[0].id == "b" and card.first_step == "step 1"


def test_living_room_shows_one_animation_card_with_its_8_steps(house: tuple[TestClient, Runtime]) -> None:
    """Living Room (front/82) holds the 8 steps of Rainbow Mix-Animation. One card stands for them: its strip is
    the first light's colour at each step, in step order (the house's chains number the steps; 82 has none of its
    own), and every step is still a chip that recalls it alone."""
    c, rt = house
    page = c.get("/room/front/82").text
    anim = [x for x in _cards(page) if x[1] == "Rainbow Mix-Animation"]
    assert len(anim) == 1, [x[1] for x in _cards(page)]
    sw, _, n, tail = anim[0]
    assert _nbands(sw) == 8 and "animation · tap shows step 1" in n and "<summary>8 steps</summary>" in tail and "player is on the bridge" not in n
    chips = re.findall(r'data-s="([^"]+)"[^>]*aria-label="Recall Rainbow Mix-Animation, step (\d)"', tail)
    assert [int(k) for _, k in chips] == list(range(1, 9))
    v1 = _v1(FRONT)["scenes"]
    assert [v1[sid]["appdata"]["data"][:8] for sid, _ in chips] == STEPS
    # the strip: step k's first-light colour
    ls = v1_lightstates(FRONT)
    first = v1[chips[0][0]]["lights"][0]
    want = "".join("%02x%02x%02x" % light_rgb(ls[sid][first]) for sid, _ in chips)
    assert re.sub(r"(.{6})..", r"\1", sw[2:]) == want
    # the card recalls step 1, as iConnectHue's own `rl:start` rule does
    assert re.search(rf'class="recall"[^>]*data-s="{chips[0][0]}"', page)


def test_a_room_with_a_chain_says_its_player_is_on_the_bridge(house: tuple[TestClient, Runtime]) -> None:
    c, _ = house
    anim = [x for x in _cards(c.get("/room/front/90").text) if x[1] == "Rainbow Mix-Animation"]
    assert len(anim) == 1 and "player is on the bridge" in anim[0][2]


def test_one_scene_named_animation_is_not_an_animation_card() -> None:
    lt = model.Light(bid=B, id="1", name="a", product="", type="Extended color light", on=True, bri=254,
                     reachable=True, plug=False, state={}, rgb=(1, 1, 1), body={})
    one = model.Scene(bid=B, id="a", name="X-Animation", type="GroupScene", group=None, lights=[lt], owner="",
                      locked=False, body={"appdata": {"data": "3CF77185_CF51000"}})
    (card,) = model.scene_cards([one])
    assert card.steps == []
    same = [model.Scene(**{**one.__dict__, "id": i, "body": {"appdata": {"data": "3CF77185_CF51000"}}}) for i in "ab"]
    assert all(cd.steps == [] for cd in model.scene_cards(same))  # two copies of one step are not a step set


# ---------------------------------------------------------------- Now on palette scenes

def _steady_light(**state: Any) -> model.Light:
    return model.Light(bid=B, id="10", name="Laundry", product="", type="Extended color light", on=True, bri=254,
                       reachable=True, plug=False, state={"on": True, "bri": 254, "effect": "none", **state},
                       rgb=(1, 1, 1), body={"capabilities": {"control": {"colorgamut": [], "ct": {"min": 153,
                                                                                                   "max": 500}}}})


def test_a_prism_scene_is_not_now_on_a_steady_light() -> None:
    """Laundry's "Rainbow" stores only on + bri per light and `prism` in its palette. A light that is on at full
    brightness with no effect matches the v1 states but is not showing the scene: no Now. The v1 cache cannot
    report a v2 effect, so an effect scene is never claimed."""
    sc = model.Scene(bid=B, id="s", name="Rainbow", type="GroupScene", group=None, lights=[_steady_light()],
                     owner="", locked=False, stored={"10": {"on": True, "bri": 254}}, palette=[{"effect": "prism"}])
    assert not sc.now
    plain = model.Scene(**{**sc.__dict__, "palette": None})
    assert plain.now  # the same states without the palette still match


def test_a_palette_colour_scene_is_not_now_when_the_light_stores_no_colour() -> None:
    """"Read": the light stores on + bri, its colour lives only in the palette. Any colour at full brightness
    would match the v1 states, so the card does not claim Now."""
    sc = model.Scene(bid=B, id="s", name="Read", type="GroupScene", group=None, lights=[_steady_light(xy=[0.6, 0.3])],
                     owner="", locked=False, stored={"10": {"on": True, "bri": 254}}, palette=[{"ct": 366}])
    assert not sc.now
