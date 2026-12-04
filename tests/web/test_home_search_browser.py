"""Home room/zone search in a real browser: it filters the tiles by name as you type, every word must be
in the name, a filtered tile still follows live state, and the Pinned strip is never filtered. Fixture
house only (no bridge, no writes). Skipped where Playwright or its Chromium is not installed."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

pw = pytest.importorskip("playwright.sync_api")

from tests.web.test_effects_bar_browser import Site, site  # noqa: E402,F401  (the fixture-house server)

# two words in the reverse of the name's order: every word must be in the name, not the phrase
TWO = "closet hall"
VISIBLE = "[...document.querySelectorAll('.tiles > .tile')].filter(t => !t.hidden && t.offsetParent).map(t => t.dataset.name)"


@pytest.fixture
def home(site: Site) -> Iterator[Any]:  # noqa: F811
    with pw.sync_playwright() as p:
        try:
            br = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
        pg = br.new_page(viewport={"width": 390, "height": 844})
        errors: list[str] = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto(site.url + "/")
        pg.wait_for_function("window.__hue_bridge_ui && window.__hue_bridge_ui.ready")
        yield pg
        assert errors == []
        br.close()


def test_search_filters_tiles_by_every_word(home: Any) -> None:
    every = home.evaluate(VISIBLE)
    assert len(every) == 59
    favs = home.locator(".favs .fav").count()
    home.fill("#tilesearch input", "CLOSET")
    shown = home.evaluate(VISIBLE)
    assert shown and all("closet" in n.lower() for n in shown)
    assert len(shown) == sum("closet" in n.lower() for n in every)
    assert home.is_hidden("#tilenone") and home.is_visible("#tilesearch .clr")
    home.fill("#tilesearch input", TWO)
    two = home.evaluate(VISIBLE)
    assert two and all("hall" in n.lower() and "closet" in n.lower() for n in two)
    assert len(two) < len(shown)  # the second word narrows the first
    assert home.locator(".favs .fav").count() == favs  # strips untouched
    home.fill("#tilesearch input", "zz no such room")
    assert home.evaluate(VISIBLE) == [] and home.is_visible("#tilenone")
    home.click("#tilesearch .clr")
    assert len(home.evaluate(VISIBLE)) == 59 and home.is_hidden("#tilenone") and home.is_hidden("#tilesearch .clr")
    assert home.url.endswith("/")  # no reload, no query string


def test_enter_does_not_reload(home: Any) -> None:
    home.fill("#tilesearch input", "closet")
    home.evaluate("window.__marker = 1")
    home.press("#tilesearch input", "Enter")
    assert home.evaluate("window.__marker") == 1


def test_filtered_tile_follows_live_state(home: Any) -> None:
    home.fill("#tilesearch input", TWO)
    tile = home.locator(".tiles > .tile:not([hidden])").first
    keys = tile.get_attribute("data-ls").split(" ")
    on = [k.split(":")[0] for k in keys]
    frames = [{"k": k, "on": True, "bri": 254, "rgb": "ff0000"} for k in on]
    home.evaluate("f => window.__hue_bridge_ui.onFrames(f)", frames)
    assert tile.locator("[data-f=count]").inner_text().startswith(f"{len(on)}/{len(on)} on")
    assert "dark" not in (tile.get_attribute("class") or "")
    frames = [{"k": k, "on": False, "bri": 254, "rgb": "ff0000"} for k in on]
    home.evaluate("f => window.__hue_bridge_ui.onFrames(f)", frames)
    assert tile.locator("[data-f=count]").inner_text().startswith(f"0/{len(on)} on")


def test_tile_hidden_by_the_search_is_still_painted(home: Any) -> None:
    home.fill("#tilesearch input", TWO)
    tile = home.locator(".tiles > .tile[hidden]").first
    name = tile.get_attribute("data-name")
    on = [t.split(":")[0] for t in tile.get_attribute("data-ls").split(" ")]
    home.evaluate("f => window.__hue_bridge_ui.onFrames(f)", [{"k": k, "on": True, "bri": 254, "rgb": "00ff00"} for k in on])
    home.click("#tilesearch .clr")
    shown = home.locator(f'.tiles > .tile[data-name="{name}"]').first
    assert shown.is_visible()
    assert shown.locator("[data-f=count]").inner_text().startswith(f"{len(on)}/{len(on)} on")
