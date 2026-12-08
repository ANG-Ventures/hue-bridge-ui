"""Controls feel and layout in a real browser (audit card B): a bar follows the finger while it is held and
writes once on release, a live frame cannot snap a held bar back, the programmer keeps your place and focus across
its reload, a room shows Scenes before Lights below 900 px and beside them from 600 px, Home has two tile columns
from 600 px, the header pills stay on one line, white / colour bars have a 44 px hit area and every bar shows a
keyboard focus ring. Fixture house only (FakeControl: nothing reaches a bridge). Skipped where Playwright or its
Chromium is not installed."""

from __future__ import annotations

import time
from collections.abc import Iterator
from typing import Any

import pytest

pw = pytest.importorskip("playwright.sync_api")

from tests.web.test_effects_bar_browser import Site, site  # noqa: E402,F401  (the fixture-house server)
from tests.web.test_effects_ui import CANDLE, MIDDLE  # noqa: E402

ROOM = "/room/middle/89"  # writable bridge, four lights with brightness, white and colour bars


@pytest.fixture
def browser(site: Site) -> Iterator[Any]:  # noqa: F811
    with pw.sync_playwright() as p:
        try:
            br = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
        pages: list[Any] = []

        def open_page(path: str, w: int = 1280, h: int = 800, **kw: Any) -> Any:
            pg = br.new_page(viewport={"width": w, "height": h}, **kw)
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
        br.close()


def _open_drawer(pg: Any) -> None:
    """a room's white and colour bars live in each light row's drawer: open the first row's"""
    pg.locator(".light [data-more]").first.click()


def _drag(pg: Any, sel: str, probe: str, frames: Any = None) -> tuple[list[Any], int, int]:
    """press at 80 % of the bar, move to 60 / 40 / 25 %, read `probe` at each stop, release. Returns what the bar
    showed, the writes sent while the button was down and the writes sent by the release."""
    bar = pg.locator(sel).first
    bar.scroll_into_view_if_needed()
    bb = bar.bounding_box()
    y = bb["y"] + bb["height"] / 2
    n0 = len(pg.writes)
    pg.mouse.move(bb["x"] + bb["width"] * 0.8, y)
    pg.mouse.down()
    seen = [bar.evaluate(probe)]
    for f in (0.6, 0.4, 0.25):
        pg.mouse.move(bb["x"] + bb["width"] * f, y, steps=4)
        if frames is not None:
            pg.evaluate("f => window.__hue_bridge_ui.onFrames(f)", frames)
        seen.append(bar.evaluate(probe))
    down = len(pg.writes) - n0
    pg.mouse.up()
    pg.wait_for_timeout(300)
    return seen, down, len(pg.writes) - n0 - down


def test_brightness_bar_follows_the_finger_and_writes_once(browser: Any) -> None:
    pg = browser(ROOM)
    seen, down, up = _drag(pg, ".light .lum", "b => [b.querySelector('.fill').style.width, b.querySelector('[data-f=pct]').textContent]")
    assert len({s[0] for s in seen}) == 4 and len({s[1] for s in seen}) == 4, seen  # moved at every stop
    assert all(s[0] == s[1] for s in seen), seen  # the label is the fill
    assert down == 0 and up == 1
    assert not pg.locator(".light .lum").first.evaluate("b => b.classList.contains('drag')")


def test_white_and_colour_bars_follow_the_finger_and_write_once(browser: Any) -> None:
    pg = browser(ROOM)
    _open_drawer(pg)
    seen, down, up = _drag(pg, ".light .ctbar:not(.hue)", "b => [b.querySelector('.k').style.left, b.closest('.ct').querySelector('[data-f=ctv]').textContent]")
    assert len({s[0] for s in seen}) == 4 and len({s[1] for s in seen}) == 4, seen
    assert down == 0 and up == 1
    seen, down, up = _drag(pg, ".light .ctbar.hue", "b => b.querySelector('.k').style.left")
    assert len(set(seen)) == 4, seen
    assert down == 0 and up == 1


def test_a_live_frame_does_not_snap_a_held_bar(browser: Any) -> None:
    pg = browser(ROOM)
    key = pg.locator(".light").first.get_attribute("data-ls").split(":")[0]
    frame = [{"k": key, "on": True, "bri": 254, "rgb": "ff8844", "mode": "xy", "ct": None}]  # 100 %, every stop
    seen, _, _ = _drag(pg, ".light .lum", "b => b.querySelector('[data-f=pct]').textContent", frames=frame)
    assert "100%" not in seen[1:], seen
    pg.evaluate("f => window.__hue_bridge_ui.onFrames(f)", frame)  # released: frames paint the bar again
    assert pg.locator(".light .lum [data-f=pct]").first.inner_text() == "100%"


def test_programmer_change_keeps_place_and_focus(browser: Any) -> None:
    pg = browser("/program/middle/62", 390, 844)
    sel = [x for x in pg.query_selector_all("form#progform .ev select") if x.is_visible()][-1]
    sel.scroll_into_view_if_needed()
    name, y0, top0 = sel.get_attribute("name"), pg.evaluate("scrollY"), sel.evaluate("e => e.getBoundingClientRect().top")
    assert y0 > 500  # far down the page: a reload that lands at the top would show
    target = next(o for o in sel.evaluate("e => [...e.options].map(o => o.value)") if o and o != sel.input_value())
    with pg.expect_navigation():
        sel.select_option(target)
    pg.wait_for_function("window.__hue_bridge_ui && window.__hue_bridge_ui.ready")
    after = pg.locator(f'[name="{name}"]')
    assert after.input_value() == target
    assert abs(after.evaluate("e => e.getBoundingClientRect().top") - top0) <= 2
    assert pg.evaluate("document.activeElement.name") == name


def _top(pg: Any, sel: str) -> float:
    return float(pg.locator(sel).first.evaluate("e => e.getBoundingClientRect().top + scrollY"))


def test_phone_room_shows_lights_before_scenes(browser: Any) -> None:
    pg = browser(ROOM, 390, 844)
    hero, scenes, lights = _top(pg, ".hero"), _top(pg, ".scenegrid"), _top(pg, ".lights")
    assert hero < lights < scenes


def test_tablet_step_two_tile_columns_and_scenes_beside_lights(browser: Any) -> None:
    pg = browser("/", 820, 1180)
    assert pg.evaluate("new Set([...document.querySelectorAll('.tiles > .tile')].map(t => Math.round(t.getBoundingClientRect().left))).size") == 2
    pg.goto(pg.url.rsplit("/", 1)[0] + ROOM)
    lights, scenes = pg.locator(".lights").first.bounding_box(), pg.locator(".scenegrid").first.bounding_box()
    assert scenes["x"] > lights["x"] + lights["width"] - 1  # a column of its own, right of the lights
    assert abs(scenes["y"] - lights["y"]) < 40  # beside them, not under them
    assert pg.evaluate("document.documentElement.scrollWidth") == 820


def _running(site: Site) -> None:  # noqa: F811
    """two running effects, so the header shows its effects pill (hidden at 0) with its longest words"""
    site.engine.op_list += [{"op_id": f"op-hdr{k}", "residency": "host", "bridge_id": MIDDLE, "lights": ["8"],
                             "spec": CANDLE, "started_at": time.time() - 60, "reconnects": 0, "restore": {},
                             "close_reason": None, "state": "running"} for k in (1, 2)]


def test_header_pills_stay_on_one_line_on_a_phone(site: Site, browser: Any) -> None:  # noqa: F811
    _running(site)
    pg = browser("/", 390, 844)
    heights = pg.evaluate("[...document.querySelectorAll('header.top .cap-pill')].map(e => Math.round(e.getBoundingClientRect().height))")
    assert heights and max(heights) <= 46, heights
    assert "effects running" in pg.locator(".fx-pill").inner_text()


def test_bars_have_a_44px_hit_area_and_a_focus_ring(browser: Any) -> None:
    pg = browser(ROOM)
    pg.evaluate("document.querySelectorAll('.light .drawer').forEach(d => d.hidden = false)")  # every row's bars
    hs = pg.evaluate("[...document.querySelectorAll('.ctbar input')].map(i => Math.round(i.getBoundingClientRect().height))")
    assert hs and min(hs) >= 44, hs
    for sel in (".light .lum input", ".light .ctbar input"):
        ring = pg.locator(sel).first.evaluate("i => { i.focus({focusVisible: true}); return getComputedStyle(i.parentElement).outlineStyle; }")
        assert ring == "solid", sel


def test_no_transitions_under_reduced_motion(browser: Any) -> None:
    pg = browser(ROOM, reduced_motion="reduce")
    assert pg.locator(".lum .fill").first.evaluate("e => getComputedStyle(e).transitionDuration") == "0s"
    pg2 = browser(ROOM)
    assert pg2.locator(".lum .fill").first.evaluate("e => getComputedStyle(e).transitionDuration") != "0s"


# --- drag, keyboard and cancel cases ---

def test_programmer_restores_the_weekday_box_inside_a_closed_disclosure(browser: Any) -> None:
    pg = browser("/program/middle/62", 390, 844)
    box = pg.locator('#progform input[name="wd"][value="wed"]')
    box.evaluate("e => e.closest('details').open = true")  # the server renders Time window closed
    box.scroll_into_view_if_needed()
    top0 = box.evaluate("e => e.getBoundingClientRect().top")
    with pg.expect_navigation():
        box.check()
    pg.wait_for_function("window.__hue_bridge_ui && window.__hue_bridge_ui.ready")
    assert pg.evaluate("[document.activeElement.name, document.activeElement.value]") == ["wd", "wed"]  # not Monday
    after = pg.locator('#progform input[name="wd"][value="wed"]')
    assert after.is_checked() and after.evaluate("e => e.closest('details').open")
    assert abs(after.evaluate("e => e.getBoundingClientRect().top") - top0) <= 2


def test_a_drag_that_ends_where_it_began_drops_the_preview(browser: Any) -> None:
    pg = browser(ROOM)
    lum = pg.locator(".light .lum").first
    before = lum.evaluate("b => [getComputedStyle(b.querySelector('.fill')).width, b.querySelector('[data-f=pct]').textContent, b.className]")
    lum.locator("input").evaluate("""i => {
        i.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true})); const v0 = i.value;
        i.value = 10; i.dispatchEvent(new Event('input', {bubbles: true}));
        i.value = v0; i.dispatchEvent(new Event('input', {bubbles: true}));
        i.dispatchEvent(new PointerEvent('pointerup', {bubbles: true})); }""")  # no "change": nothing was committed
    pg.wait_for_timeout(400)  # past the fill transition
    assert lum.evaluate("b => [getComputedStyle(b.querySelector('.fill')).width, b.querySelector('[data-f=pct]').textContent, b.className]") == before
    assert pg.writes == []


def test_a_cancelled_drag_after_the_value_moved_lets_live_frames_repaint(browser: Any) -> None:
    """The browser cancels a drag after the value moved and sends no "change". The bar
    must drop `drag` and follow the next live frame; nothing is written."""
    pg = browser(ROOM)
    lum = pg.locator(".light .lum").first
    key = pg.locator(".light").first.get_attribute("data-ls").split(":")[0]
    lum.locator("input").evaluate("""i => {
        i.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true}));
        i.value = 10; i.dispatchEvent(new Event('input', {bubbles: true}));
        i.value = 12; i.dispatchEvent(new Event('input', {bubbles: true}));
        i.dispatchEvent(new PointerEvent('pointercancel', {bubbles: true})); }""")  # moved, then cancelled: no "change"
    pg.wait_for_timeout(100)
    assert not lum.evaluate("b => b.classList.contains('drag')")
    frame = [{"k": key, "on": True, "bri": 127, "rgb": "ff8844", "mode": "xy", "ct": None}]  # 50 %
    pg.evaluate("f => window.__hue_bridge_ui.onFrames(f)", frame)
    assert lum.evaluate("b => [b.querySelector('.fill').style.width, b.querySelector('[data-f=pct]').textContent, "
                        "b.querySelector('input').value]") == ["50%", "50%", "50"]
    assert pg.writes == []


def test_a_live_frame_does_not_reset_the_held_kelvin_label(browser: Any) -> None:
    pg = browser(ROOM)
    _open_drawer(pg)
    key = pg.locator(".light").first.get_attribute("data-ls").split(":")[0]
    frame = [{"k": key, "on": True, "bri": 200, "rgb": "ffc48c", "mode": "ct", "ct": 400}]  # 2500 K
    seen, _, _ = _drag(pg, ".light .ctbar:not(.hue)", "b => b.closest('.ct').querySelector('[data-f=ctv]').textContent", frames=frame)
    assert "2500 K" not in seen[1:] and len(set(seen)) == 4, seen


HUE_WORDS = [(20, "red"), (45, "amber"), (70, "gold"), (160, "green"), (200, "teal"), (260, "blue"), (300, "violet"), (340, "magenta")]


def test_the_colour_label_names_the_held_hue(browser: Any) -> None:
    pg = browser("/devices/middle/light/8")  # a room row's drawer shows a swatch, not words: the light page names it
    seen, _, _ = _drag(pg, ".ctbar.hue", "b => [+b.querySelector('input').value, b.closest('.ct').querySelector('[data-f=huev]').textContent]")
    for v, word in seen:
        assert word == next((n for lim, n in HUE_WORDS if v < lim), "red"), seen
    assert len({w for _, w in seen}) >= 2, seen  # 80 % -> 25 % crosses named ranges


SWATCH = "b => getComputedStyle(b.closest('.ct').querySelector('.cdot')).backgroundColor"


def test_the_drawer_swatch_follows_the_held_colour_and_goes_back_when_refused(browser: Any) -> None:
    """A room row's drawer shows a swatch in place of the colour words: it follows the colour bar while held, and
    shows the bridge's colour again when the write is refused or the drag is cancelled."""
    pg = browser(ROOM)
    _open_drawer(pg)
    hue = pg.locator(".light .ctbar.hue").first
    bridge = hue.evaluate(SWATCH)
    pg.route("**/api/write/**", lambda r: r.fulfill(status=409, content_type="application/json",
                                                   body='{"ok": false, "code": "BRIDGE", "reason": "test refusal"}'))
    seen, down, up = _drag(pg, ".light .ctbar.hue", SWATCH)
    assert len(set(seen)) == 4 and bridge not in seen, (bridge, seen)  # a new colour at every stop
    assert down == 0 and up == 1
    pg.wait_for_function("(b => b.closest('.light').querySelector('.wnote.bad'))(document.querySelector('.light .ctbar.hue'))")
    assert hue.evaluate(SWATCH) == bridge  # refused: back to the bridge's colour
    n0 = len(pg.writes)
    held = hue.locator("input").evaluate("""i => {
        i.dispatchEvent(new PointerEvent('pointerdown', {bubbles: true}));
        i.value = 200; i.dispatchEvent(new Event('input', {bubbles: true}));
        const c = getComputedStyle(i.closest('.ct').querySelector('.cdot')).backgroundColor;
        i.dispatchEvent(new PointerEvent('pointercancel', {bubbles: true})); return c; }""")  # moved, then cancelled
    pg.wait_for_timeout(100)
    assert held != bridge and hue.evaluate(SWATCH) == bridge and len(pg.writes) == n0


def test_header_wraps_rather_than_clip_a_pill_at_320px(site: Site, browser: Any) -> None:  # noqa: F811
    _running(site)
    pg = browser("/", 320, 700)
    pg.evaluate("document.querySelector('header.top .cap-pill:not(.fx-pill) span:last-child').textContent = '237/1000 rules'")
    pills = pg.evaluate("[...document.querySelectorAll('header.top .cap-pill')].map(e => { const r = e.getBoundingClientRect(); return [Math.round(r.right), Math.round(r.height)]; })")
    assert len(pills) == 2 and all(right <= 320 and h <= 46 for right, h in pills), pills
    assert "effects running" in pg.locator(".fx-pill").inner_text()


FX_PAGE = "/effects?tab=run&room=middle/82"  # Sam's Closet: the Run tab's action bar, one streamable light (8)


def _header_fits(pg: Any, w: int) -> None:
    """nothing in the header spills past the viewport, the visible pills do not overlap each other or the status line"""
    assert pg.evaluate("document.documentElement.scrollWidth") == w
    assert pg.evaluate("(e => e.scrollWidth <= e.clientWidth)(document.querySelector('header.top'))")
    boxes = pg.evaluate("""[...document.querySelectorAll('header.top .cap-pill, header.top .ro-note')]
        .filter(e => e.getClientRects().length).map(e => { const r = e.getBoundingClientRect();
        return [r.left, r.top, r.right, r.bottom]; })""")
    for i, a in enumerate(boxes):
        assert a[2] <= w + 0.5, (w, boxes)
        for b in boxes[i + 1:]:
            assert a[2] <= b[0] or b[2] <= a[0] or a[3] <= b[1] or b[3] <= a[1], (w, boxes)


@pytest.mark.parametrize(("w", "h"), [(320, 700), (390, 844), (820, 1180), (1280, 800)])
def test_effects_pill_hidden_at_zero_and_shown_in_place_by_a_start(site: Site, browser: Any, w: int, h: int) -> None:  # noqa: F811
    # owner request, 2026-12-02: no "0 effects running" chip; a Start shows it, a Stop hides it,
    # with no reload
    pg = browser(FX_PAGE, w, h)
    pill = pg.locator("header.top .fx-pill")
    pg.evaluate("window.__noReload = 1")
    assert pill.count() == 1 and pill.is_hidden() and pill.bounding_box() is None
    assert pg.evaluate("document.querySelector('header.top .fx-pill').getClientRects().length") == 0
    _header_fits(pg, w)
    pg.click("#fxbar [data-f=go]")
    pg.wait_for_selector("#fxbar[data-state=running]", timeout=10000)
    pill.wait_for(state="visible")
    assert pill.inner_text().split() == ["1", "effect", "running"] and pill.get_attribute("aria-label") == "1 effect running"
    assert "live" in (pill.get_attribute("class") or "") and pill.get_attribute("href") == "/effects?tab=running"
    _header_fits(pg, w)
    pg.click("#fxbar [data-f=stop]")
    pg.wait_for_selector("#fxbar[data-state=idle]", timeout=10000)
    pill.wait_for(state="hidden")
    assert pill.count() == 1 and pill.bounding_box() is None
    _header_fits(pg, w)
    assert pg.evaluate("window.__noReload") == 1  # the same document throughout


@pytest.fixture
def four_writable(monkeypatch: pytest.MonkeyPatch) -> None:
    """every fixture bridge writable (FakeControl writes Middle only); requested before `browser` builds the site"""
    from tests._fixtures import BACK, BACKYARD, FRONT
    from tests.web.test_effects_ui import FakeControl

    monkeypatch.setattr(FakeControl, "writable", lambda self: frozenset({FRONT, BACK, MIDDLE, BACKYARD}))


def test_the_rail_status_line_shows_every_writable_bridge_at_1280(four_writable: None, browser: Any) -> None:
    # four-bridge house, 2026-12-06: "ace · writes: front, back, middle, b…" cut the last bridge in the 220 px rail.
    # The line wraps instead; below 900 px it stays hidden (the phone layout is unchanged).
    pg = browser("/", 1280, 800)
    note = pg.locator("header.top p.ro-note")
    assert note.is_visible()
    text = note.inner_text()
    names = text.split("writes: ", 1)[1].split(", ")
    assert len(names) == 4 and all(names), text
    assert pg.evaluate("(e => e.scrollWidth <= e.clientWidth && e.scrollHeight <= e.clientHeight)"
                       "(document.querySelector('header.top p.ro-note'))"), text
    _header_fits(pg, 1280)
    phone = browser("/", 390, 844)
    assert phone.locator("header.top p.ro-note").is_hidden()
