"""The offline demo house in a real browser: every refused control answers DEMO_TEXT in place, nothing looks
changed and nothing is sent. The production wiring (`build_app` over the --offline fixtures) in Chromium; skipped
where Playwright or its Chromium is not installed (CI's browser job is red on a skip). Rendered pages:
tests/web/test_demo_house.py.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pw = pytest.importorskip("playwright.sync_api")

import uvicorn  # noqa: E402
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402

from hue_bridge_ui.config import load  # noqa: E402
from hue_bridge_ui.runtime import Runtime, build_app  # noqa: E402
from hue_bridge_ui.web.app import DEMO_TEXT  # noqa: E402
from tests._fixtures import HOUSE_ENV  # noqa: E402
from tests.web.test_controls_feel_browser import _header_fits  # noqa: E402
from tests.web.test_effects_bar_browser import _port  # noqa: E402
from tests.web.test_web import _offline_root  # noqa: E402


@pytest.fixture
def demo_site(tmp_path: Path) -> Iterator[str]:
    secret = secrets.token_hex(16)
    (tmp_path / "secret").write_text(secret + "\n")
    env = {"HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"), "HUE_BRIDGE_UI_SOCKET": str(tmp_path / "s.sock"),
           "HUE_BRIDGE_UI_DB": str(tmp_path / "state.db")}
    settings = load({**HOUSE_ENV, **env}, offline=_offline_root(tmp_path, poison=False))
    with Runtime(settings) as rt:
        rt.start_offline(settings.offline)  # type: ignore[arg-type]
        app = build_app(rt)  # the production wiring: offline means demo

        class Inject(BaseHTTPMiddleware):  # what Caddy adds in front of Hue Bridge UI
            async def dispatch(self, request: Any, call_next: Any) -> Any:
                h = dict(request.scope["headers"])
                h[b"host"] = b"ui.example"
                h[b"x-hue-bridge-ui-secret"] = secret.encode()
                h[b"x-hue-bridge-ui-principal"] = b"ace"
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
            yield f"http://127.0.0.1:{port}"
        finally:
            server.should_exit = True
            th.join(timeout=10)


@pytest.fixture
def page(demo_site: str) -> Iterator[Any]:
    with pw.sync_playwright() as p:
        try:
            br = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
        opened: list[Any] = []

        def open_page(path: str) -> Any:
            pg = br.new_page(viewport={"width": 390, "height": 844})
            pg.errors, pg.sent = [], []
            pg.on("pageerror", lambda e: pg.errors.append(str(e)))
            pg.on("request", lambda r: r.method != "GET" and pg.sent.append(f"{r.method} {r.url}"))
            pg.goto(demo_site + path)
            pg.wait_for_function("window.__hue_bridge_ui && window.__hue_bridge_ui.ready")
            opened.append(pg)
            return pg

        yield open_page
        for pg in opened:
            assert pg.errors == [] and pg.sent == [], (pg.errors, pg.sent)  # nothing is ever sent
        br.close()


NOTES = "() => [...document.querySelectorAll('.wnote')].filter(n => !n.hidden).map(n => n.textContent)"


@pytest.mark.parametrize("w,h", [(320, 640), (390, 844), (700, 900), (1280, 800)])
def test_demo_label_is_visible_before_any_tap(page: Any, w: int, h: int) -> None:
    """`.ro-note` once showed only in the >= 900 px rail, so a phone saw no "Demo house"."""
    for path in ("/", "/room/middle/82"):
        pg = page(path)
        pg.set_viewport_size({"width": w, "height": h})
        lab = pg.locator("p.ro-note")
        assert lab.is_visible() and lab.inner_text() == "Demo house", (path, w)
        box = lab.bounding_box()
        assert box and box["y"] >= 0 and box["y"] + box["height"] <= h and box["x"] >= 0, (path, w, box)
        _header_fits(pg, w)  # nothing scrolls sideways, the label overlaps no pill


def test_power_on_the_demos_first_room_shows_the_note(page: Any) -> None:
    pg = page("/")
    tile = pg.locator("[data-ls]", has=pg.locator("button.orb[data-act=toggle]")).first
    orb = tile.locator("button.orb[data-act=toggle]").first
    before = orb.get_attribute("aria-pressed")
    orb.click()
    note = tile.locator(".wnote")
    note.wait_for(state="visible")
    assert note.inner_text() == DEMO_TEXT
    assert orb.get_attribute("aria-pressed") == before  # the orb does not look as if it switched


def test_a_refused_power_tap_repaints_nothing(page: Any) -> None:
    """The plug's status and every slider keep what the page showed (a repaint once invented
    `On · 100% · amber` on the plug and reset off lamps' sliders)."""
    pg = page("/devices/middle/plug/1")
    words = pg.evaluate("[...document.querySelectorAll('[data-f]')].map(e => e.textContent)")
    pg.locator("button.orb[data-act=toggle]").first.click()
    pg.wait_for_function(f"({NOTES})().length > 0")
    assert pg.evaluate("[...document.querySelectorAll('[data-f]')].map(e => e.textContent)") == words
    pg = page("/")
    vals = pg.evaluate("[...document.querySelectorAll('input[type=range]')].map(r => r.value)")
    for i in range(pg.locator("button.orb[data-act=toggle]").count()):
        pg.locator("button.orb[data-act=toggle]").nth(i).click()
    assert pg.evaluate("[...document.querySelectorAll('input[type=range]')].map(r => r.value)") == vals


def test_every_demo_control_answers_the_same_note(page: Any) -> None:
    """brightness, scene recall, pin, new scene and effect start: DEMO_TEXT in place, nothing moves, nothing sent."""
    pg = page("/")
    rng = pg.locator(".tile input[type=range][data-act=bri]").first
    before = rng.input_value()
    rng.focus()
    pg.keyboard.press("ArrowLeft")
    pg.keyboard.press("ArrowLeft")
    pg.wait_for_function(f"({NOTES})().length > 0")
    assert pg.evaluate(NOTES) == [DEMO_TEXT]
    assert rng.input_value() == before  # the slider went back: nothing looks changed

    pg = page("/room/middle/82")
    now = pg.evaluate("[...document.querySelectorAll('.scard')].map(c => c.classList.contains('now'))")
    pg.locator(".scard [data-act=recall]").first.click()
    pg.wait_for_function(f"({NOTES})().length > 0")
    assert pg.evaluate(NOTES) == [DEMO_TEXT]
    assert pg.evaluate("[...document.querySelectorAll('.scard')].map(c => c.classList.contains('now'))") == now
    pg = page("/room/middle/82")
    pin = pg.locator("button.pinbtn[data-pin]")
    pressed = pin.get_attribute("aria-pressed")
    pin.click()
    pg.wait_for_function(f"({NOTES})().length > 0")
    assert pg.evaluate(NOTES) == [DEMO_TEXT] and pin.get_attribute("aria-pressed") == pressed

    pg = page("/scenes/new?room=middle/82&mode=current")
    pg.locator("#sceneform button[type=submit]").first.click()
    pg.wait_for_function(f"({NOTES})().length > 0")
    assert pg.evaluate(NOTES) == [DEMO_TEXT]

    pg = page("/effects?tab=run&room=middle/82")
    pg.locator("#fxbar button").first.click()
    pg.wait_for_function(f"({NOTES})().length > 0")
    assert pg.evaluate(NOTES) == [DEMO_TEXT]
