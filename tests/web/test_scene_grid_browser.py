"""Scene cards pack into columns with no holes. The grid's rows used to be as tall as their tallest
card, so the demo house's first room (Library: \"Rainbow Mix-Animation\" has a three-line subtitle and an \"8 steps\"
footer) left a card-sized hole under its short neighbour. The cards now flow down CSS columns: no gap between two
cards in a column is wider than the grid gap, the column count is what the old grid gave at each width, and the
reading order (down each column, then the next) is the DOM order, so Tab walks the cards the way the eye does.
Fixture house only (no bridge, no writes). Skipped where Playwright or its Chromium is not installed."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

pw = pytest.importorskip("playwright.sync_api")

from tests.web.test_effects_bar_browser import Site, site  # noqa: E402,F401  (the fixture-house server)

ROOM = "/room/front/87"  # Library, the demo house's first room on Home
GAP = 10  # .scenegrid column-gap and the card's margin-bottom (style.css)
CARDS = """g => [...g.querySelectorAll(':scope > .scard')].map(c => { const r = c.getBoundingClientRect();
  return {t: c.querySelector('.t').textContent, x: Math.round(r.left), top: r.top, bottom: r.bottom}; })"""


@pytest.fixture
def browser(site: Site) -> Iterator[Any]:  # noqa: F811
    with pw.sync_playwright() as p:
        try:
            br = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
        pages: list[Any] = []

        def open_page(path: str, w: int) -> Any:
            pg = br.new_page(viewport={"width": w, "height": 900})
            pg.errors = []
            pg.on("pageerror", lambda e: pg.errors.append(str(e)))
            pg.goto(site.url + path)
            pg.wait_for_function("window.__hue_bridge_ui && window.__hue_bridge_ui.ready")
            pages.append(pg)
            return pg

        yield open_page
        for pg in pages:
            assert pg.errors == []
        br.close()


def _columns(cards: list[dict[str, Any]]) -> list[list[dict[str, Any]]]:
    xs = sorted({c["x"] for c in cards})
    return [sorted((c for c in cards if c["x"] == x), key=lambda c: c["top"]) for x in xs]


def _assert_packed(cards: list[dict[str, Any]], ncols: int) -> None:
    cols = _columns(cards)
    assert len(cols) == ncols, [[c["t"] for c in col] for col in cols]
    for col in cols:
        for a, b in zip(col, col[1:]):
            assert 0 <= b["top"] - a["bottom"] <= GAP + 1, (a, b)  # no hole, no overlap
    assert [c["t"] for col in cols for c in col] == [c["t"] for c in cards]  # visual order == DOM (Tab) order


@pytest.mark.parametrize(("w", "ncols"), [(1280, 2), (1440, 3), (390, 2)])
def test_room_scene_cards_have_no_holes(browser: Any, w: int, ncols: int) -> None:
    """ncols is what the old `repeat(auto-fill, minmax(156px, 1fr))` grid gave at that width (measured on main):
    the panel is 2 columns wide at 390 too, so the same packing holds there."""
    pg = browser(ROOM, w)
    cards = pg.locator(".scenegrid").first.evaluate(CARDS)
    assert len(cards) == 9
    tall = next(c for c in cards if c["t"].startswith("Rainbow Mix"))
    assert tall["bottom"] - tall["top"] > 150  # the card that made the hole is still the tall one
    _assert_packed(cards, ncols)


def test_opening_steps_keeps_the_card_in_place(browser: Any) -> None:
    """opening a card's steps re-balances the other cards, never the one under the pointer"""
    pg = browser(ROOM, 1440)
    grid = pg.locator(".scenegrid").first
    before = next(c for c in grid.evaluate(CARDS) if c["t"].startswith("Rainbow Mix"))
    pg.locator(".scard .steps summary").first.click()
    cards = grid.evaluate(CARDS)
    after = next(c for c in cards if c["t"].startswith("Rainbow Mix"))
    assert (after["x"], after["top"]) == (before["x"], before["top"])
    assert after["bottom"] > before["bottom"]
    _assert_packed(cards, 3)


def test_scenes_page_cards_have_no_holes(browser: Any) -> None:
    pg = browser("/scenes", 390)  # mixed card heights at this width
    grids = pg.locator(".scenegrid")
    assert grids.count() > 1
    for i in range(grids.count()):
        cards = grids.nth(i).evaluate(CARDS)
        _assert_packed(cards, min(2, len(cards)))
