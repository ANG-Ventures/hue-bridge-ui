"""Brightness bar handle in a real browser: at every bar width the app has (Home tiles at 390, 820 and
1280 px viewports, the room hero, the room's light rows, the light page; favourites carry no bar) and at 1, 5, 8, 15, 28, 50, 85, 90, 96 and
100 %, the handle's boxes never intersect the label's or the number's text box, the handle stays inside the
bar's rounded shape (visible), marks the level, and sits under the finger while a bar is dragged. Fixture house only
(FakeControl: nothing reaches a bridge). Skipped where Playwright or its Chromium is not installed."""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

pw = pytest.importorskip("playwright.sync_api")

from tests.web.test_effects_bar_browser import Site, site  # noqa: E402,F401  (the fixture-house server)

VALUES = (1, 5, 8, 15, 28, 50, 85, 90, 96, 100)
VIEWPORTS = ((390, 844), (820, 1180), (1280, 800))
TILE = ".tile .lum:has(input:not([data-ro]):not([data-lock]))"  # a tile on the writable bridge (a read-only one ignores a drag)
BARS = (("/", TILE), ("/room/middle/89", ".hero .lum"), ("/room/middle/89", ".light .lum"), ("/devices/middle/light/8", ".lum"))

# Sets the bar to v the way a finger does (an "input" event: app.js paints the fill and the number, sends nothing),
# then returns the handle's boxes, the text boxes of the label and the number (a Range over each text node: the
# glyph run, not the flex item), the bar's box and its corner radius.
PROBE = """(b, v) => {
  const r = b.querySelector('input'); r.value = v; r.dispatchEvent(new Event('input', {bubbles: true}));
  const box = e => { const x = e.getBoundingClientRect(); return [x.left, x.top, x.right, x.bottom]; };
  const txt = s => { const g = document.createRange(); g.selectNodeContents(s); return box(g); };
  const [lab, num] = b.querySelectorAll('.lbl span');
  return {ticks: [...b.querySelectorAll('.fill i')].map(box), lab: txt(lab), num: txt(num), bar: box(b),
          rad: parseFloat(getComputedStyle(b).borderTopLeftRadius), pct: num.textContent,
          vis: [...b.querySelectorAll('.fill i')].map(i => getComputedStyle(i).visibility)};
}"""


def _hit(a: list[float], b: list[float]) -> bool:
    return a[0] < b[2] and b[0] < a[2] and a[1] < b[3] and b[1] < a[3]


def _in_stadium(x: float, y: float, bar: list[float], rad: float) -> bool:
    """the point is inside the bar's rounded (pill) shape, where `overflow:hidden` does not clip it"""
    left, top, right, bottom = bar
    r = min(rad, (bottom - top) / 2, (right - left) / 2)
    cy = (top + bottom) / 2
    for cx in (left + r, right - r):
        if (x < left + r and cx == left + r) or (x > right - r and cx == right - r):
            return (x - cx) ** 2 + (y - cy) ** 2 <= r * r
    return left <= x <= right and top <= y <= bottom


@pytest.fixture
def browser(site: Site) -> Iterator[Any]:  # noqa: F811
    with pw.sync_playwright() as p:
        try:
            br = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
        pages: list[Any] = []

        def open_page(path: str, w: int, h: int) -> Any:
            pg = br.new_page(viewport={"width": w, "height": h})
            pg.errors, pg.writes = [], []
            pg.on("pageerror", lambda e: pg.errors.append(str(e)))
            pg.on("request", lambda r: pg.writes.append(r.url) if "/api/write/" in r.url else None)
            pg.goto(site.url + path)
            pg.wait_for_function("window.__hue_bridge_ui && window.__hue_bridge_ui.ready")
            pages.append(pg)
            return pg

        yield open_page
        for pg in pages:
            assert pg.errors == []
            assert pg.writes == []  # "input" previews only: nothing was sent
        br.close()


@pytest.mark.parametrize("w,h", VIEWPORTS)
@pytest.mark.parametrize("path,sel", BARS)
def test_handle_never_crosses_the_label_or_the_number(browser: Any, path: str, sel: str, w: int, h: int) -> None:
    pg = browser(path, w, h)
    bar = pg.locator(sel).first
    bar.scroll_into_view_if_needed()
    for v in VALUES:
        m = bar.evaluate(PROBE, v)
        assert m["pct"] == f"{v}%", m
        assert len(m["ticks"]) == 2 and m["vis"] == ["visible", "visible"], m
        for t in m["ticks"]:
            assert not _hit(t, m["lab"]), (w, sel, v, "label", m)
            assert not _hit(t, m["num"]), (w, sel, v, "number", m)
            assert t[2] - t[0] >= 2.5 and t[3] - t[1] >= 7.5, m  # a handle you can see
            for x in (t[0], t[2]):
                for y in (t[1], t[3]):
                    assert _in_stadium(x, y, m["bar"], m["rad"]), (w, sel, v, "clipped by the rounded end", m)
        left, _, right, _ = m["bar"]
        cx = (m["ticks"][0][0] + m["ticks"][0][2]) / 2
        want = left + 1 + 16 + (right - left - 2 - 32) * (v - 1) / 99  # 1 px border, 16 px inset, range 1..100
        assert abs(cx - want) <= 1.5, (w, sel, v, cx, want)  # the handle marks the level
        assert m["ticks"][0][0] == m["ticks"][1][0]  # one handle, one x


@pytest.mark.parametrize("w,h", ((390, 844), (1280, 800)))
def test_handle_sits_under_the_finger(browser: Any, w: int, h: int) -> None:
    pg = browser("/", w, h)
    bar = pg.locator(TILE).first
    bar.scroll_into_view_if_needed()
    bb = bar.bounding_box()
    y = bb["y"] + bb["height"] / 2
    pg.mouse.move(bb["x"] + bb["width"] * 0.7, y)
    pg.mouse.down()
    for f in (0.7, 0.5, 0.2, 0.05, 0.95):
        x = bb["x"] + bb["width"] * f
        pg.mouse.move(x, y, steps=3)
        t = bar.evaluate("b => { const r = b.querySelector('.fill i').getBoundingClientRect(); return (r.left + r.right) / 2; }")
        want = min(max(x, bb["x"] + 17), bb["x"] + bb["width"] - 17)  # past the 16 px inset it rests at 1 / 100 %
        assert abs(t - want) <= 3, (w, f, t, want)  # within a value step of the pointer
    pg.mouse.up()
    pg.wait_for_timeout(300)
    pg.writes.clear()  # the release wrote once; the drag write count is covered in test_controls_feel_browser


@pytest.mark.parametrize("v", (1, 2, 50, 100))
def test_handle_sits_on_the_thumb_on_a_wide_bar(browser: Any, v: int) -> None:
    """The range runs 1..100, so the thumb centre is at (v - 1) / 99 of the inset span; the
    handle sits there too, at 1 % and 2 % on a wide bar (the room hero at 1920 px), not 1 % of the track ahead."""
    pg = browser("/room/middle/89", 1920, 1000)
    bar = pg.locator(".hero .lum").first
    bar.scroll_into_view_if_needed()
    m = bar.evaluate(PROBE, v)
    left, _, right, _ = m["bar"]
    assert right - left > 600, m  # a wide bar: 1 % of it is > 5 px
    cx = (m["ticks"][0][0] + m["ticks"][0][2]) / 2
    thumb = left + 1 + 16 + (right - left - 2 - 32) * (v - 1) / 99  # the native thumb centre (32 px thumb)
    assert abs(cx - thumb) <= 1.0, (v, cx, thumb)


def test_an_off_bar_shows_no_handle(browser: Any) -> None:
    pg = browser("/", 1280, 800)
    off = pg.locator(".tile .lum.off")
    if not off.count():
        pytest.skip("fixture house has no room that is off")
    assert off.first.evaluate("b => getComputedStyle(b.querySelector('.fill')).visibility") == "hidden"
