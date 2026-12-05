"""The demo house (`setup --offline` on `tests/fixtures/house-a`) paints scene cards from the dump's v2 scene actions.

Offline there is no bridge to `GET /scenes/<id>`, and the v1 scene list never carries `lightstates`, so before this
only Middle (which ships a `v1_scene_lightstates.json`) and the scenes with a v2 palette were painted: Front showed
139 of its 182 scenes unread. The v2 dump holds every v2 scene's per-light `actions`; `scenestates.seed_actions` maps
them to the v1 light-state shape the cards already paint from. A light-states file still wins, and the live path
(the poll thread's reads) is untouched. A scene that still has no colour offline keeps the hatched `p-none` strip
and does not promise a read that cannot happen.
"""

from __future__ import annotations

import json
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hue_bridge_ui.bridge import scenestates
from hue_bridge_ui.bridge.cache import SCENE_STATES, ResourceCache
from hue_bridge_ui.config import load
from hue_bridge_ui.runtime import Runtime, build_app
from tests._fixtures import FIXTURES, FRONT, HOUSE_ENV, MIDDLE
from tests.web.test_scene_cards import _cards
from tests.web.test_scene_palettes import v1_lightstates

FRONT_IP, MIDDLE_IP = "192.0.2.122", "192.0.2.201"


@pytest.fixture(scope="module")
def demo() -> Iterator[tuple[TestClient, Runtime]]:
    import tempfile
    tmp = Path(tempfile.mkdtemp())
    secret = secrets.token_urlsafe(32)
    (tmp / "secret").write_text(secret)
    settings = load({**HOUSE_ENV, "HUE_BRIDGE_UI_SECRET_FILE": str(tmp / "secret"), "HUE_BRIDGE_UI_DB": str(tmp / "d.db")},
                    offline=FIXTURES)
    with Runtime(settings) as rt:
        rt.start_offline(FIXTURES)
        with TestClient(build_app(rt), base_url="http://ui.example",
                        headers={"x-hue-bridge-ui-secret": secret, "x-hue-bridge-ui-principal": "ace"}) as c:
            yield c, rt


def _rows(rt: Runtime, bid: str) -> dict[str, Any]:
    return {sid: row["lightstates"] for sid, row in rt.cache.items(bid, SCENE_STATES)}


def test_front_paints_every_scene_whose_v2_actions_carry_colour(demo: tuple[TestClient, Runtime]) -> None:
    _, rt = demo
    rows = _rows(rt, FRONT)
    oracle = v1_lightstates(FRONT_IP)  # the tests' own v2 -> v1 mapping, written before this seam existed
    coloured = {sid for sid, ls in oracle.items() if any("xy" in st or "ct" in st for st in ls.values())}
    assert len(coloured) >= 161, len(coloured)
    painted = {sid for sid, ls in rows.items() if ls and any("xy" in st or "ct" in st for st in ls.values())}
    assert coloured <= painted, sorted(coloured - painted)[:5]
    for sid, ls in oracle.items():  # same states the oracle derives: on, bri 1..254, xy or mirek
        assert rows.get(sid, {}) == ls, sid


def test_a_light_states_file_still_wins(demo: tuple[TestClient, Runtime]) -> None:
    _, rt = demo
    file_ls = json.loads((FIXTURES / MIDDLE_IP / "v1_scene_lightstates.json").read_text())
    rows = _rows(rt, MIDDLE)
    assert rows and all(rows[sid] == {k: dict(v) for k, v in file_ls[sid].items()} for sid in rows)


def test_a_scene_with_no_v2_actions_gets_no_row(tmp_path: Path) -> None:
    c = ResourceCache(tmp_path / "c.db")
    listing = {"a": {"name": "A", "lastupdated": "2026-01-01T00:00:00"}, "b": {"name": "B", "lastupdated": "x"},
               "c": {"name": "C", "lastupdated": "y"}}
    c.rebuild(FRONT, {"scenes": listing}, classes=("scenes",))
    v2 = [{"type": "light", "id": "L1", "id_v1": "/lights/7"},
          {"type": "scene", "id_v1": "/scenes/a", "actions": [
              {"target": {"rid": "L1", "rtype": "light"},
               "action": {"on": {"on": True}, "dimming": {"brightness": 50.0}, "color_temperature": {"mirek": 370}}}]},
          {"type": "scene", "id_v1": "/scenes/b", "actions": []}]  # "c" has no v2 twin at all
    assert scenestates.seed_actions(c, FRONT, v2) == 1
    assert dict(c.items(FRONT, SCENE_STATES))["a"]["lightstates"] == {"7": {"on": True, "bri": 127, "ct": 370}}
    assert {sid for sid, _ in c.items(FRONT, SCENE_STATES)} == {"a"}


def test_offline_an_unpainted_card_keeps_the_hatch_and_promises_no_read(demo: tuple[TestClient, Runtime]) -> None:
    """Backyard Up (backyard/82) shows the Rainbow Mix-Animation card for 8 foreign LightScenes its chain recalls:
    LightScenes have no v2 twin, so offline nothing paints them. The card keeps `p-none` and says nothing extra."""
    c, _ = demo
    cards = _cards(c.get("/room/backyard/82").text)
    assert any(sw == "p-none" for _, sw, *_ in cards), cards
    assert not [n for *_, n in cards if "not read yet" in n]


def test_offline_front_living_room_says_not_read_nowhere(demo: tuple[TestClient, Runtime]) -> None:
    c, _ = demo
    cards = _cards(c.get("/room/front/82").text)
    assert cards and not [n for *_, n in cards if "not read yet" in n]
    assert all(sw != "p-none" for _, sw, *_ in cards), cards  # before: most of them p-none
