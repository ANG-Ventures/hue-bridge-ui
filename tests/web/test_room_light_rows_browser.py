"""A room's lights as one-line rows in a real browser: orb, the brightness bar carrying the light's name, a chevron
that opens a drawer (white, colour, Kelvin, product, the light's own page), one drawer open at a time.

The fixture house has no group of 12 lights, so `site12` serves a temp copy whose Front zone "Kitchen and Living Room"
(81) holds 12: nine colour lamps (one in white mode, two at 25 % and 47 %), two off, one smart plug. The repo fixture
is untouched. Measured: whole rows on one 390 x 844 phone screen at the Lights heading (above the bottom nav) and on
1280 x 800, every target >= 44 px, the name's WCAG contrast over the pixels of the bar under it (label hidden, so the
text shadow is not counted) at every fill. Skipped where Playwright or its Chromium is not installed.
"""

from __future__ import annotations

import io
import json
import secrets
import struct
import threading
import time
import zlib
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pw = pytest.importorskip("playwright.sync_api")

import uvicorn  # noqa: E402
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402

from hue_bridge_ui.config import load  # noqa: E402
from hue_bridge_ui.runtime import Runtime  # noqa: E402
from hue_bridge_ui.web.app import create_app  # noqa: E402
from tests._fixtures import FRONT, HOUSE_ENV  # noqa: E402
from tests.web.test_effects_bar_browser import Engine, Site, _port  # noqa: E402
from tests.web.test_effects_ui import FakeControl  # noqa: E402
from tests.web.test_web import _offline_root  # noqa: E402

ZONE = "/room/front/81"
TWELVE = ["6", "11", "8", "3", "5", "7", "9", "21", "34", "19", "20", "36"]  # 19, 20 off; 36 the smart plug
LONG = {"21": "Kitchen island pendant by sink 1", "34": "Kitchen island pendant by sink 2"}


def _twelve(root: Path) -> None:
    for f in root.glob("*/v1_full.json"):
        dump = json.loads(f.read_text())
        if dump["config"]["bridgeid"] != FRONT:
            continue
        dump["groups"]["81"]["lights"] = list(TWELVE)
        lt = dump["lights"]
        lt["11"]["state"].update(colormode="ct", ct=153)  # the palest white the lamp makes: the name's hardest fill
        lt["9"]["state"]["bri"] = 64  # 25 %
        lt["21"]["state"]["bri"] = 120  # 47 %
        for k, n in LONG.items():  # two long names that differ only at the end (a bridge allows 32 characters)
            lt[k]["name"] = n
        f.write_text(json.dumps(dump))


@pytest.fixture
def site12(tmp_path: Path) -> Iterator[Site]:
    secret = secrets.token_hex(16)
    (tmp_path / "secret").write_text(secret + "\n")
    env = {"HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"), "HUE_BRIDGE_UI_SOCKET": str(tmp_path / "s.sock"),
           "HUE_BRIDGE_UI_DB": str(tmp_path / "state.db")}
    root = _offline_root(tmp_path, poison=False)
    _twelve(root)
    settings = load({**HOUSE_ENV, **env}, offline=root)
    engine = Engine()
    with Runtime(settings) as rt:
        rt.start_offline(settings.offline)  # type: ignore[arg-type]
        app = create_app(rt, secret=secret.encode(), principals=frozenset({"ace"}), allowed_hosts=frozenset({"ui.example"}),
                         control=FakeControl(), effects=engine)  # type: ignore[arg-type]

        class Inject(BaseHTTPMiddleware):  # what Caddy adds in front of Hue Bridge UI
            async def dispatch(self, request: Any, call_next: Any) -> Any:
                h = dict(request.scope["headers"])
                h[b"host"] = b"ui.example"
                h[b"x-hue-bridge-ui-secret"] = secret.encode()
                h[b"x-hue-bridge-ui-principal"] = b"ace"
                if b"origin" in h:
                    h[b"origin"] = b"https://ui.example"
                request.scope["headers"] = list(h.items())
                request.scope["scheme"] = "https"
                return await call_next(request)

        port = _port()
        server = uvicorn.Server(uvicorn.Config(Inject(app), host="127.0.0.1", port=port, log_level="warning"))
        th = threading.Thread(target=server.run, daemon=True)
        th.start()
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        try:
            yield Site(f"http://127.0.0.1:{port}", engine)
        finally:
            server.should_exit = True
            th.join(timeout=10)


@pytest.fixture
def browser(site12: Site) -> Iterator[Any]:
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
            pg.goto(site12.url + path)
            pg.wait_for_function("window.__hue_bridge_ui && window.__hue_bridge_ui.ready")
            pages.append(pg)
            return pg

        yield open_page
        for pg in pages:
            assert pg.errors == []
        br.close()


# whole rows inside the window and above the phone's fixed bottom nav (at >= 900 px the nav sits in the header)
COUNT = """() => {
  const n = document.querySelector('nav.main').getBoundingClientRect(), bottom = n.top > innerHeight / 2 ? n.top : innerHeight;
  const rows = [...document.querySelectorAll('.lights > .light')].map(r => r.getBoundingClientRect());
  return {rows: rows.length, whole: rows.filter(b => b.top >= 0 && b.bottom <= bottom).length, bottom,
          heights: [...new Set(rows.map(b => Math.round(b.height)))], width: document.documentElement.scrollWidth};
}"""
AT_LIGHTS = "() => [...document.querySelectorAll('.section h3')].find(h => h.textContent.startsWith('Lights')).scrollIntoView({block: 'start'})"


def _closed_rows(pg: Any) -> int:
    return int(pg.evaluate("document.querySelectorAll('.lights > .light.open').length"))


@pytest.mark.parametrize("w,h", [(390, 844), (1280, 800)])
def test_twelve_lights_fit_one_screen_at_the_lights_heading(browser: Any, w: int, h: int) -> None:
    pg = browser(ZONE, w, h)
    on_load = pg.evaluate(COUNT)
    pg.evaluate(AT_LIGHTS)
    at = pg.evaluate(COUNT)
    print(f"{w}x{h}: on load {on_load['whole']} whole rows, at the Lights heading {at['whole']} of {at['rows']}")
    assert at["rows"] == 12 and at["heights"] == [46], at
    assert at["whole"] == 12, at
    assert at["width"] == w and on_load["width"] == w  # nothing scrolls sideways


# the room's sections top to bottom as drawn, and in DOM (reading and tab) order
ORDER = """() => {
  const hs = [...document.querySelectorAll('.roomgrid .hero, .roomgrid .section > h3')];
  const name = e => e.classList.contains('hero') ? 'hero' : e.textContent.trim().split(/[\\s\\d]/)[0];
  const drawn = [...hs].sort((a, b) => a.getBoundingClientRect().top - b.getBoundingClientRect().top
                                    || a.getBoundingClientRect().left - b.getBoundingClientRect().left);
  return {dom: hs.map(name), drawn: drawn.map(name)};
}"""


@pytest.mark.parametrize("w,h,first_screen", [(390, 844, 5), (700, 900, 7), (1280, 800, 6)])
def test_lights_come_before_scenes_and_are_on_the_first_screen(browser: Any, w: int, h: int, first_screen: int) -> None:
    pg = browser(ZONE, w, h)
    order = pg.evaluate(ORDER)
    assert order["dom"] == ["hero", "Lights", "Scenes", "Switches"], order
    if w < 900:  # no visual reorder: what is seen is what is read and tabbed
        assert order["drawn"] == order["dom"], order
    else:  # the laptop keeps its two columns: hero and Lights on the left, Scenes and Switches on the right
        x = pg.evaluate("() => [...document.querySelectorAll('.roomgrid .section > h3')].map(e => e.getBoundingClientRect().left)")
        assert x[0] < x[1], x
    on_load = pg.evaluate(COUNT)
    print(f"{w}x{h}: {on_load['whole']} whole light rows on load")
    assert on_load["whole"] >= first_screen, on_load


def test_row_carries_orb_named_bar_and_chevron_and_nothing_else(browser: Any) -> None:
    pg = browser(ZONE, 390, 844)
    rows = pg.evaluate("""() => [...document.querySelectorAll('.lights > .light')].map(r => ({
      name: r.querySelector('.lum .lbl > span:first-child, .lpill .nm').textContent,
      text: [...r.children].filter(c => !c.hidden && c.getBoundingClientRect().height).map(c => c.innerText).join(' ').trim(),
      plug: r.classList.contains('plug'), lum: !!r.querySelector('.lum'), fill: !!r.querySelector('.lum .fill'),
      orb: !!r.querySelector(':scope > button.orb[data-act=toggle]'),
      more: r.querySelector(':scope > button[data-more]').getAttribute('aria-label')}))""")
    assert len(rows) == 12
    for r in rows:
        assert r["orb"] and r["more"] == f"More for {r['name']}, closed", r
        # the visible row is the name and the level only: no product, no colour words, no id fragment
        rest = r["text"].replace(r["name"], "").strip()
        assert rest in ("", "off") or rest.endswith("%"), r
    plug = [r for r in rows if r["plug"]]
    assert len(plug) == 1 and not plug[0]["lum"] and not plug[0]["fill"]  # a plug: the orb and its name, no bar


def test_chevron_opens_one_drawer_at_a_time_by_keyboard(browser: Any) -> None:
    pg = browser(ZONE, 390, 844)
    first, second = pg.locator(".lights > .light").nth(0), pg.locator(".lights > .light").nth(3)
    name = first.locator("[data-more]").get_attribute("data-name")
    first.locator("[data-more]").focus()
    pg.keyboard.press("Enter")
    assert first.locator(".drawer").is_visible() and _closed_rows(pg) == 1
    assert first.locator("[data-more]").get_attribute("aria-expanded") == "true"
    assert first.locator("[data-more]").get_attribute("aria-label") == f"More for {name}, open"
    drawer = first.locator(".drawer")
    assert drawer.locator("input[data-act=ct]").count() == 1 and drawer.locator("input[data-act=hue]").count() == 1
    assert drawer.locator("[data-f=ctv]").inner_text().endswith(" K")  # the Kelvin number
    # Tab walks from the chevron into the drawer: white, colour, then the light's own page (named for the light)
    seen = []
    for _ in range(3):
        pg.keyboard.press("Tab")
        seen.append(pg.evaluate("document.activeElement.getAttribute('aria-label')"))
    assert seen == [f"Colour temperature {name}", f"Colour {name}", f"Open this light: {name}"], seen
    second.locator("[data-more]").click()
    assert second.locator(".drawer").is_visible() and not first.locator(".drawer").is_visible()
    assert first.locator("[data-more]").get_attribute("aria-expanded") == "false" and _closed_rows(pg) == 1
    second.locator("[data-more]").click()
    assert _closed_rows(pg) == 0 and not second.locator(".drawer").is_visible()


def test_long_names_that_differ_at_the_end_are_whole_in_the_drawer(browser: Any) -> None:
    """On a phone the row's label truncates, so two names that differ only at the end look the same in their rows;
    the drawer starts with the whole name, wrapping, so the two can be told apart."""
    pg = browser(ZONE, 390, 844)
    seen = []
    for name in LONG.values():
        row = pg.locator(".lights > .light", has=pg.locator(f'[data-more][data-name="{name}"]'))
        label = row.locator(".lum .lbl > span:first-child")
        assert label.evaluate("e => e.scrollWidth > e.clientWidth"), name  # the row shows it cut short
        row.locator("[data-more]").click()
        full = row.locator(".drawer .dname")
        assert full.is_visible() and full.inner_text() == name
        # nothing of it is clipped: every glyph is inside the drawer, which is inside the screen
        box, drawer = full.bounding_box(), row.locator(".drawer").bounding_box()
        assert full.evaluate("e => e.scrollWidth <= e.clientWidth && getComputedStyle(e).whiteSpace !== 'nowrap'")
        assert drawer["x"] <= box["x"] and box["x"] + box["width"] <= drawer["x"] + drawer["width"] <= 390
        seen.append(full.inner_text())
    assert seen[0] != seen[1] and pg.evaluate("document.documentElement.scrollWidth") == 390


def test_every_target_is_44_px_both_ways(browser: Any) -> None:
    pg = browser(ZONE, 390, 844)
    pg.locator(".lights > .light [data-more]").first.click()  # the open drawer's bars and link count too
    small = pg.evaluate("""() => [...document.querySelectorAll('.lights button, .lights a, .lights input')]
      .filter(e => e.getClientRects().length).map(e => [e.getAttribute('aria-label') || e.textContent.trim(), e.getBoundingClientRect()])
      .filter(([, b]) => b.width < 44 || b.height < 44).map(([n, b]) => `${n} ${Math.round(b.width)}x${Math.round(b.height)}`)""")
    assert small == []


# ---------------------------------------------------------------- contrast
def _png_pixels(png: bytes) -> tuple[int, int, list[bytes]]:
    """RGBA rows of an 8-bit RGB/RGBA PNG (what Chromium writes): enough decoder for a screenshot, no Pillow."""
    f = io.BytesIO(png)
    assert f.read(8) == b"\x89PNG\r\n\x1a\n"
    w = h = 0
    ctype, idat = 6, b""
    while True:
        n, = struct.unpack(">I", f.read(4))
        kind, data = f.read(4), f.read(n)
        f.read(4)
        if kind == b"IHDR":
            w, h, depth, ctype = struct.unpack(">IIBB", data[:10])
            assert depth == 8 and ctype in (2, 6)
        elif kind == b"IDAT":
            idat += data
        elif kind == b"IEND":
            break
    bpp = 4 if ctype == 6 else 3
    raw, stride, rows, prev = zlib.decompress(idat), w * bpp, [], bytearray(w * bpp)
    for y in range(h):
        ft, line = raw[y * (stride + 1)], bytearray(raw[y * (stride + 1) + 1:(y + 1) * (stride + 1)])
        for i in range(stride):
            a = line[i - bpp] if i >= bpp else 0
            b, c = prev[i], prev[i - bpp] if i >= bpp else 0
            if ft == 1:
                line[i] = (line[i] + a) & 255
            elif ft == 2:
                line[i] = (line[i] + b) & 255
            elif ft == 3:
                line[i] = (line[i] + (a + b) // 2) & 255
            elif ft == 4:
                p = a + b - c
                pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                line[i] = (line[i] + (a if pa <= pb and pa <= pc else b if pb <= pc else c)) & 255
        rows.append(bytes(line) if bpp == 4 else bytes(x for i in range(w) for x in (*line[i * 3:i * 3 + 3], 255)))
        prev = line
    return w, h, rows


def _lum(rgb: tuple[int, int, int]) -> float:
    def ch(v: int) -> float:
        s = v / 255
        return s / 12.92 if s <= 0.04045 else ((s + 0.055) / 1.055) ** 2.4
    return 0.2126 * ch(rgb[0]) + 0.7152 * ch(rgb[1]) + 0.0722 * ch(rgb[2])


def _ratio(a: float, b: float) -> float:
    hi, lo = max(a, b), min(a, b)
    return (hi + 0.05) / (lo + 0.05)


def _worst(pg: Any, row: Any) -> tuple[float, tuple[int, int, int]]:
    """lowest contrast of the name's colour against the brightest bar pixel under the name's glyphs: one shot with
    the label transparent (the bar alone), one with it painted a marker colour; the glyph pixels are where they clearly differ.
    No text shadow in either, so the shadow's help is not counted."""
    nm = row.locator(".lum .lbl > span:first-child, .lpill .nm").first
    ink = nm.evaluate("e => getComputedStyle(e).color.match(/\\d+/g).slice(0, 3).map(Number)")
    box = nm.bounding_box()
    clip = {"x": box["x"], "y": box["y"], "width": max(1, box["width"]), "height": max(1, box["height"])}
    shots = []
    for colour in ("transparent", "#ff00ff"):
        nm.evaluate(f"e => {{ e.style.setProperty('color', '{colour}'); e.closest('.lbl, .lpill').style.setProperty('text-shadow', 'none'); }}")
        shots.append(_png_pixels(pg.screenshot(clip=clip)))
    nm.evaluate("e => { e.style.removeProperty('color'); e.closest('.lbl, .lpill').style.removeProperty('text-shadow'); }")
    (w, _, bar), (_, _, text) = shots
    # a glyph pixel moved clearly toward the marker (a 1-2 level wobble at the clip's edge is resampling, not text)
    under = [(a[x * 4], a[x * 4 + 1], a[x * 4 + 2]) for a, b in zip(bar, text) for x in range(w)
             if sum(abs(a[x * 4 + i] - b[x * 4 + i]) for i in range(3)) > 48]
    assert len(under) > 50, "no glyph pixels found"
    hi = max(under, key=_lum)
    return _ratio(_lum(tuple(ink)), _lum(hi)), hi


def test_name_meets_wcag_aa_over_every_fill(browser: Any) -> None:
    pg = browser(ZONE, 390, 844)
    pg.evaluate(AT_LIGHTS)
    rows = pg.locator(".lights > .light")
    worst = min(_worst(pg, rows.nth(i)) for i in range(rows.count()))
    print(f"fixture rows: lowest contrast {worst[0]:.2f} over rgb{worst[1]}")
    assert worst[0] >= 4.5, worst
    # the brightest fill a bar can paint (white light) at every level, so the end of the fill passes under the name
    row = rows.first
    row.evaluate("r => r.style.setProperty('--g', '#ffffff')")
    row.locator(".lum").evaluate("l => l.style.setProperty('--g', '#ffffff')")
    out = []
    for p in range(5, 101, 5):
        row.locator(".lum .fill").evaluate(f"f => f.style.width = '{p}%'")
        pg.wait_for_timeout(200)
        out.append((_worst(pg, row)[0], p))
    print("white fill: " + " ".join(f"{p}%={r:.2f}" for r, p in out))
    assert min(out)[0] >= 4.5, out
