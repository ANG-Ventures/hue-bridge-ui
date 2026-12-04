"""The page's main action is on screen on load, in a real browser.

The owner's standing rule for Hue Bridge UI: the control that performs the page's action is on screen without scrolling at phone,
tablet and laptop size, and names what it will do. This reads `getBoundingClientRect()` of Preview on the programmer
(dimmer and motion), Save on the scene creator (9 and 24 lights) and the Program link on the accessory page at
390x844, 820x1180 and 1280x800, and checks that the sticky bar does not cover the last field once the form is scrolled
to its end, that the drawn hardware is capped on a phone and that each drawn button opens its binding. Fixture
house only (FakeControl: nothing reaches a bridge). Skipped where Playwright or its Chromium is not installed.
"""

from __future__ import annotations

from collections.abc import Iterator
from typing import Any

import pytest

pw = pytest.importorskip("playwright.sync_api")

from tests.web.test_effects_bar_browser import Site, site  # noqa: E402,F401  (the fixture-house server)

SIZES = [(390, 844), (820, 1180), (1280, 800)]
PREVIEW = "button[formaction$='/plan']"
SAVE = "#sceneform [data-act=save]"
PROGRAM = "a.cta[href^='/program/']"
CASES = [
    ("/program/middle/62", PREVIEW, "Preview the install"),  # Sam's Room Ifk Dimmer
    ("/program/middle/9", PREVIEW, "Preview the install"),  # Dgifulio Sensor
    ("/scenes/new?room=front/81&mode=palette", SAVE, "Save to Kitchen and Living Room"),  # 9 lights
    ("/scenes/new?room=front/91&mode=palette", SAVE, "Save to Front & Middle Lodge"),  # 24 lights
    ("/devices/middle/dimmer/62", PROGRAM, "Program this dimmer switch"),
    ("/devices/middle/motion/9", PROGRAM, "Program this motion sensor"),
]

# the window the page can use: above the phone's fixed bottom nav (0 px tall from 900 px, where the nav is a rail)
_RECT = """sel => { const e = document.querySelector(sel), r = e.getBoundingClientRect(), nav = document.querySelector('nav.main');
  const navTop = getComputedStyle(nav).position === 'fixed' ? nav.getBoundingClientRect().top : innerHeight;
  return {top: r.top, bottom: r.bottom, left: r.left, right: r.right, w: innerWidth, h: navTop, text: e.textContent.trim()}; }"""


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


@pytest.mark.parametrize("w,h", SIZES, ids=[f"{w}x{h}" for w, h in SIZES])
@pytest.mark.parametrize("path,sel,words", CASES, ids=[c[0] for c in CASES])
def test_main_action_is_in_the_window_on_load(browser: Any, path: str, sel: str, words: str, w: int, h: int) -> None:
    pg = browser(path, w, h)
    r = pg.evaluate(_RECT, sel)
    assert 0 <= r["top"] and r["bottom"] <= r["h"] and 0 <= r["left"] and r["right"] <= r["w"], (path, w, r)
    assert r["text"].startswith(words), r["text"]  # names what it will do


@pytest.mark.parametrize("w,h", SIZES, ids=[f"{w}x{h}" for w, h in SIZES])
@pytest.mark.parametrize("path", ["/program/middle/62", "/program/middle/9", "/scenes/new?room=front/91&mode=palette"])
def test_bar_rests_in_flow_below_the_last_field(browser: Any, path: str, w: int, h: int) -> None:
    """Scrolled to the form's end, the bar sits under the last field before it instead of over it."""
    pg = browser(path, w, h)
    pg.evaluate("() => document.querySelector('.actbar').closest('form').lastElementChild.scrollIntoView({block: 'end'})")
    pg.wait_for_timeout(100)
    got = pg.evaluate("""() => { const bar = document.querySelector('.actbar'), b = bar.getBoundingClientRect();
      const before = [...bar.closest('form').querySelectorAll('select, input:not([type=hidden]), summary, button')]
        .filter(e => !bar.contains(e) && (bar.compareDocumentPosition(e) & Node.DOCUMENT_POSITION_PRECEDING) && e.offsetParent
          && e.getBoundingClientRect().height > 2 && !e.closest('details:not([open]) > :not(summary)'));
      const f = before[before.length - 1].getBoundingClientRect();
      return {field: f.bottom, bar: b.top, barBottom: b.bottom, h: innerHeight}; }""")
    assert got["field"] <= got["bar"] and got["barBottom"] <= got["h"], got


def test_long_summary_scrolls_in_the_bar_instead_of_being_cut(browser: Any) -> None:
    """A summary longer than the bar's three lines stays readable (it scrolls), never clipped."""
    pg = browser("/program/middle/62", 390, 844)
    got = pg.evaluate("""() => { const t = document.querySelector('.actbar [data-f=summary]');
      t.textContent = 'On: tap recalls Evening in Living Room Ifk. '.repeat(12);
      const end = t.scrollHeight - t.clientHeight; t.scrollTop = end;
      return {over: end, top: t.scrollTop, oy: getComputedStyle(t).overflowY, bar: document.querySelector('.actbar').getBoundingClientRect().height}; }""")
    assert got["over"] > 0 and got["oy"] == "auto" and got["top"] >= got["over"] - 1 and got["bar"] < 160, got


def test_toast_rises_above_the_bar(browser: Any) -> None:
    pg = browser("/program/middle/62", 390, 844)
    got = pg.evaluate("""() => { const t = document.getElementById('toast'); t.hidden = false; t.querySelector('.msg').textContent = 'x';
      return {toast: t.getBoundingClientRect().bottom, bar: document.querySelector('.actbar').getBoundingClientRect().top}; }""")
    assert got["toast"] <= got["bar"], got


@pytest.mark.parametrize("path,n", [("/program/middle/62", 4), ("/program/back/93", 4), ("/program/front/74", 2),
                                    ("/program/middle/9", 1)])
def test_drawing_is_capped_on_a_phone_and_each_button_opens_its_binding(browser: Any, path: str, n: int) -> None:
    pg = browser(path, 390, 844)
    hw = pg.evaluate("() => document.querySelector('.hw').firstElementChild.getBoundingClientRect().height")
    assert hw <= 170, hw  # about 160 px
    hrefs = pg.evaluate("() => [...document.querySelectorAll('.hw a')].map(a => a.getAttribute('href'))")
    assert len(hrefs) == n and all(pg.locator(h).count() == 1 for h in hrefs), hrefs
    pg.locator(".hw a").last.click()
    pg.wait_for_timeout(200)
    top = pg.evaluate("h => document.querySelector(h).getBoundingClientRect().top", hrefs[-1])
    assert 0 <= top < 844, top


def test_accessory_drawing_opens_the_programmer_at_the_binding(browser: Any) -> None:
    pg = browser("/devices/middle/dimmer/62", 390, 844)
    hrefs = pg.evaluate("() => [...document.querySelectorAll('.hw a')].map(a => a.getAttribute('href'))")
    assert hrefs == [f"/program/middle/62#bind-b{i}" for i in range(1, 5)]
    assert pg.evaluate("() => document.querySelector('.hw').firstElementChild.getBoundingClientRect().height") <= 170


def test_devices_inventory_is_one_line_on_a_phone(browser: Any) -> None:
    pg = browser("/devices", 390, 844)
    got = pg.evaluate("""() => { const s = document.querySelector('.devsum');
      return {h: s.getBoundingClientRect().height, lh: parseFloat(getComputedStyle(s).lineHeight), cut: s.scrollWidth > s.clientWidth,
              stray: [...document.querySelectorAll('.bridge .stats')].some(x => x.textContent.trim().startsWith('·'))}; }""")
    assert got["h"] <= got["lh"] * 1.5 and not got["cut"] and not got["stray"], got
