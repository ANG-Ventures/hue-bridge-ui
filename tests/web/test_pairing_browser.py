"""The Pair page in a real browser (add-on mode): on screen without scrolling at 390 and 1280 wide, the countdown and
the result in place, and the page coming back by itself once /health answers from a restarted server. A middleware
plays the Supervisor (TCP peer, ingress headers, prefix stripped); the bridge is `tests.fakebridge` on 127.0.0.1.
Skipped where Playwright or its Chromium is not installed (CI's browser job is red on a skip).
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

pw = pytest.importorskip("playwright.sync_api")

import uvicorn  # noqa: E402
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402
from starlette.responses import PlainTextResponse  # noqa: E402

from hue_bridge_ui.config import load  # noqa: E402
from hue_bridge_ui.pairing import PairingJob  # noqa: E402
from hue_bridge_ui.runtime import Runtime, build_app  # noqa: E402
from hue_bridge_ui.web.ingress import SUPERVISOR  # noqa: E402
from tests.fakebridge import PKI, FakeBridge, make_pki, serve  # noqa: E402
from tests.web.test_effects_bar_browser import _port  # noqa: E402
from tests.web.test_pairing import BID, _dump, _env  # noqa: E402

PREFIX = "/api/hassio_ingress/BrowserTok3n0123456789"


@pytest.fixture(scope="module")
def pki(tmp_path_factory: pytest.TempPathFactory) -> PKI:
    return make_pki(tmp_path_factory.mktemp("pki"), BID)


@pytest.fixture
def site(tmp_path: Path, pki: PKI, monkeypatch: pytest.MonkeyPatch) -> Iterator[tuple[str, Runtime]]:
    data = (tmp_path / "data").resolve()
    data.mkdir()
    monkeypatch.setenv("HUE_BRIDGE_UI_HOME", str(data))
    with Runtime(load(_env(data, pki))) as rt:
        rt.start_live(threads=False)

        # `rt.health_502["arm"]`: how many /health polls after the restart get Home Assistant's ingress 502 (the
        # add-on's port is closed while the process re-execs)
        rt.health_502 = {"arm": 0, "left": 0, "served": 0}  # type: ignore[attr-defined]

        def restart() -> None:  # what the re-exec looks like from the page: /health answers from a new process
            rt.health_502["left"] = rt.health_502["arm"]  # type: ignore[attr-defined]
            rt.started_at += 1000.0

        rt.pairing = PairingJob(data, ca=pki.ca, restart=restart, boot=rt.started_at, wait_s=2.0,
                                restart_after_s=0.5, allow=lambda ip: True)
        app = build_app(rt)

        class Supervisor(BaseHTTPMiddleware):
            async def dispatch(self, request: Any, call_next: Any) -> Any:
                scope = request.scope
                if scope["path"].startswith(PREFIX):
                    scope["path"] = scope["path"][len(PREFIX):] or "/"
                    scope["raw_path"] = scope["path"].encode()
                scope["client"] = (SUPERVISOR, 50000)
                h = [(k, v) for k, v in scope["headers"] if k not in (b"x-ingress-path", b"x-remote-user-id")]
                scope["headers"] = h + [(b"x-ingress-path", PREFIX.encode()), (b"x-remote-user-id", b"u1")]
                down = rt.health_502  # type: ignore[attr-defined]
                if scope["path"] == "/health" and down["left"] > 0:
                    down["left"] -= 1
                    down["served"] += 1
                    return PlainTextResponse("502: Bad Gateway", status_code=502)
                return await call_next(request)

        port = _port()
        server = uvicorn.Server(uvicorn.Config(Supervisor(app), host="127.0.0.1", port=port, log_level="warning"))
        th = threading.Thread(target=server.run, daemon=True)
        th.start()
        deadline = time.monotonic() + 10
        while not server.started and time.monotonic() < deadline:
            time.sleep(0.05)
        assert server.started
        try:
            yield f"http://127.0.0.1:{port}{PREFIX}", rt
        finally:
            server.should_exit = True
            th.join(timeout=10)


@pytest.fixture
def browser() -> Iterator[Any]:
    with pw.sync_playwright() as p:
        try:
            br = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
        yield br
        br.close()


def _open(br: Any, url: str, width: int, height: int) -> Any:
    pg = br.new_page(viewport={"width": width, "height": height})
    pg.errors = []
    pg.on("pageerror", lambda e: pg.errors.append(str(e)))
    pg.goto(url + "/")
    pg.wait_for_function("window.__hue_bridge_ui && window.__hue_bridge_ui.ready")
    return pg


def _until(pg: Any, js: str, timeout: float = 15.0) -> None:
    """Poll `js` from here: the page's CSP (script-src 'self') blocks the eval Playwright's in-page polling uses."""
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        try:
            if pg.evaluate(js):
                return
        except pw.Error:  # navigating: the old document is gone
            pass
        time.sleep(0.1)
    raise AssertionError(f"never true: {js}")


def _on_screen(pg: Any, selector: str) -> bool:
    return bool(pg.eval_on_selector(selector, """el => { const r = el.getBoundingClientRect();
        return r.width > 0 && r.height > 0 && r.top >= 0 && r.left >= 0 && r.bottom <= innerHeight
               && r.right <= innerWidth; }"""))


@pytest.mark.parametrize("width, height", [(390, 844), (1280, 800)])
def test_the_pair_page_fits_without_scrolling(site: tuple[str, Runtime], browser: Any, width: int,
                                              height: int) -> None:
    url, _rt = site
    pg = _open(browser, url, width, height)
    assert pg.locator("h2").inner_text() == "Pair a bridge"
    for sel in ("#pairform input[name=address]", "#pairform button[type=submit]", "#pairform .caps"):
        assert _on_screen(pg, sel), (width, sel)
    assert pg.locator("#pairform button[type=submit]").inner_text() == "Pair this bridge"
    assert pg.locator("nav.main").count() == 0
    assert pg.evaluate("document.scrollingElement.scrollLeft") == 0
    assert pg.evaluate("document.documentElement.scrollWidth <= innerWidth"), width
    assert pg.errors == []


@pytest.mark.parametrize("width, height", [(390, 844), (1280, 800)])
def test_pairing_counts_down_then_the_page_comes_back_by_itself(site: tuple[str, Runtime], browser: Any, pki: PKI,
                                                                width: int, height: int) -> None:
    url, rt = site
    fb = FakeBridge(dump=_dump(BID, "Paired Room"), key="x", press_link_after=1)
    with serve(fb, pki.leaf_cert, pki.leaf_key) as port:
        pg = _open(browser, url, width, height)
        pg.evaluate("window.__before_restart = 1")
        pg.fill("#pairform input[name=address]", f"127.0.0.1:{port}")
        pg.click("#pairform button[type=submit]")
        note = pg.locator("#pairform .wnote")
        _until(pg, "document.querySelector('#pairform .wnote').textContent.includes('Press the round link button')")
        assert "s left." in note.inner_text() and pg.locator("#pairform button").is_disabled()
        _until(pg, "window.__before_restart === undefined"
                   " || document.querySelector('#pairform .wnote').textContent.includes('is paired')")
        # the page loads Home only once /health answers with another started_at (no timer)
        _until(pg, "window.__before_restart === undefined")
        assert pg.url.rstrip("/") == url
        assert fb.paired and json.loads((Path(rt.settings.env["HUE_BRIDGE_UI_HOME"]) / "settings.json").read_text())
        assert pg.errors == []


def test_a_button_never_pressed_answers_in_place(site: tuple[str, Runtime], browser: Any, pki: PKI) -> None:
    url, rt = site
    fb = FakeBridge(dump=_dump(BID, "Paired Room"), key="x")
    with serve(fb, pki.leaf_cert, pki.leaf_key) as port:
        pg = _open(browser, url, 390, 844)
        pg.fill("#pairform input[name=address]", f"127.0.0.1:{port}")
        pg.click("#pairform button[type=submit]")
        pg.wait_for_selector("#pairform .wnote.bad", timeout=15000)
        # named as the countdown named it, not by the bridge id (four-bridge house, 2026-12-06)
        assert pg.locator("#pairform .wnote").inner_text() == \
            f"Bridge {BID[-4:]}: the link button was not pressed within 2 s."
        assert not pg.locator("#pairform button").is_disabled() and _on_screen(pg, "#pairform .wnote")
        assert not fb.paired and not (Path(rt.settings.env["HUE_BRIDGE_UI_HOME"]) / "settings.json").exists()
        assert pg.errors == []


def test_a_public_address_is_refused_in_place(site: tuple[str, Runtime], browser: Any) -> None:
    url, rt = site
    from hue_bridge_ui.pairing import lan_address

    rt.pairing.allow = lan_address
    pg = _open(browser, url, 390, 844)
    pg.fill("#pairform input[name=address]", "8.8.8.8")
    pg.click("#pairform button[type=submit]")
    pg.wait_for_selector("#pairform .wnote.bad")
    assert "not on your local network" in pg.locator("#pairform .wnote").inner_text()
    assert pg.errors == []


def test_the_page_waits_through_ingress_502s_while_the_server_restarts(site: tuple[str, Runtime], browser: Any,
                                                                      pki: PKI) -> None:
    # Home Assistant's ingress answers 502 while the add-on re-execs after a pairing: the page keeps polling
    # /health and still opens Home once the new process answers
    url, rt = site
    rt.health_502["arm"] = 3  # type: ignore[attr-defined]
    fb = FakeBridge(dump=_dump(BID, "Paired Room"), key="x", press_link_after=1)
    with serve(fb, pki.leaf_cert, pki.leaf_key) as port:
        pg = _open(browser, url, 1280, 800)
        pg.evaluate("window.__before_restart = 1")
        pg.fill("#pairform input[name=address]", f"127.0.0.1:{port}")
        pg.click("#pairform button[type=submit]")
        _until(pg, "window.__before_restart === undefined", timeout=20.0)
        assert rt.health_502["served"] == 3 and rt.health_502["left"] == 0  # type: ignore[attr-defined]
        assert pg.url.rstrip("/") == url
        assert pg.errors == []
