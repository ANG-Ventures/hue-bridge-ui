"""The demo house in a real browser: on the first room the home page lists, no scene card says its colours are
"not read yet" (offline nothing will read them; the cards paint from the dump's v2 scene actions). The first room
is Backyard Up: on main 8 of its 16 cards said "colours not read yet". Served the way
`setup --offline` serves it (`build_app` over `start_offline`). Skipped where Playwright or its Chromium is not
installed (a skip is red in CI's browser job).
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
from tests._fixtures import FIXTURES, HOUSE_ENV  # noqa: E402
from tests.web.test_effects_bar_browser import _port  # noqa: E402


@pytest.fixture
def demo_url(tmp_path: Path) -> Iterator[str]:
    secret = secrets.token_hex(16)
    (tmp_path / "secret").write_text(secret + "\n")
    settings = load({**HOUSE_ENV, "HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"),
                     "HUE_BRIDGE_UI_DB": str(tmp_path / "state.db")}, offline=FIXTURES)
    with Runtime(settings) as rt:
        rt.start_offline(FIXTURES)
        app = build_app(rt)

        class Inject(BaseHTTPMiddleware):  # what Caddy adds in front of Hue Bridge UI
            async def dispatch(self, request: Any, call_next: Any) -> Any:
                h = dict(request.scope["headers"])
                h[b"host"] = b"ui.example"
                h[b"x-hue-bridge-ui-secret"] = secret.encode()
                h[b"x-hue-bridge-ui-principal"] = b"ace"
                request.scope["headers"] = list(h.items())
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


def test_first_demo_room_has_no_card_waiting_for_a_read(demo_url: str) -> None:
    with pw.sync_playwright() as p:
        try:
            br = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
        try:
            pg = br.new_page(viewport={"width": 390, "height": 844})
            errors: list[str] = []
            pg.on("pageerror", lambda e: errors.append(str(e)))
            pg.goto(demo_url + "/?f=room")
            href = pg.locator(".tiles a.open").first.get_attribute("href")
            assert href and href.startswith("/room/"), href
            pg.goto(demo_url + href)
            pg.wait_for_function("window.__hue_bridge_ui && window.__hue_bridge_ui.ready")
            cards = pg.locator(".scard").all_inner_texts()
            painted = pg.evaluate("() => [...document.querySelectorAll('.scard > .sw')].filter("
                                  "e => !e.classList.contains('p-none')).length")
            print(f"{href}: {len(cards)} scene cards, {painted} painted")
            assert cards, href
            assert [t for t in cards if "not read yet" in t] == []
            # all but the Rainbow Mix-Animation card (foreign LightScenes: no v2 twin, nothing to paint offline)
            assert painted >= len(cards) - 1, (painted, len(cards))
            assert errors == []
        finally:
            br.close()
