"""Results show in place, nothing navigates on a timer, in a real browser against real
write paths: the runtime over the writable TLS fake bridge (`wrig`, tests/writer/conftest.py) for scene create,
duplicate and delete, and the programmer over the rule fake bridge (`r`, tests/compiler/test_install.py) for a
program install. Nothing here reaches a real bridge: every write goes from Chromium to Hue Bridge UI's app, which writes to
the in-process fake. Skipped where Playwright or its Chromium is not installed.
"""

from __future__ import annotations

import re
import secrets
import socket
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any
from urllib.parse import urlencode

import pytest

pw = pytest.importorskip("playwright.sync_api")

import uvicorn  # noqa: E402
from starlette.middleware.base import BaseHTTPMiddleware  # noqa: E402

from hue_bridge_ui.config import load  # noqa: E402
from hue_bridge_ui.control import DirectControl  # noqa: E402
from hue_bridge_ui.runtime import Runtime, build_app  # noqa: E402
from hue_bridge_ui.web.app import create_app  # noqa: E402
from tests.compiler.test_install import R, r  # noqa: E402,F401  (the RuleBridge + writer fixture)
from tests.web.test_programmer import DIMMER, _Cache, _pc  # noqa: E402
from tests._fixtures import DEV_BRIDGE, HOUSE_ENV
from tests.writer.conftest import WRig  # noqa: E402
from tests.writer.conftest import wrig as wrig  # noqa: E402,F401  (the writable fake bridge, used by name)

B = "EC5EEDFFFEAF55DC"
SETTLE_MS = 3000  # the old redirects fired after 0.9 s and 1.5 s; the toast's Undo lives 9 s


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@contextmanager
def _serve(app: Any, secret: str) -> Iterator[str]:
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
        yield f"http://127.0.0.1:{port}"
    finally:
        server.should_exit = True
        th.join(timeout=10)


@pytest.fixture
def scene_site(wrig: WRig, tmp_path: Path) -> Iterator[str]:  # noqa: F811
    secret = secrets.token_urlsafe(32)
    (tmp_path / "secret").write_text(secret)
    env = {"HUE_BRIDGE_UI_BRIDGES": f"{B}@127.0.0.1:{wrig.port}", f"HUE_BRIDGE_UI_KEYFILE_{B}": str(wrig.keyfile),
           "HUE_BRIDGE_UI_CA": str(wrig.pki.ca), "HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"),
           "HUE_BRIDGE_UI_DB": str(tmp_path / "d.db"), "HUE_BRIDGE_UI_SSE": "0", "HUE_BRIDGE_UI_WRITABLE_BRIDGES": B,
           "HUE_BRIDGE_UI_JOURNAL_DIR": str(tmp_path / "j"), "HUE_BRIDGE_UI_ALLOWED_HOSTS": "ui.example"}
    rt = Runtime(load({**HOUSE_ENV, **env}))
    rt.start_live(threads=False)
    wrig.w.close()  # the app opens its own writer on the same fake
    rt.open_writers()
    try:
        with _serve(build_app(rt), secret) as url:
            yield url
    finally:
        rt.close()
        wrig.w = wrig.writer(store="after")


@pytest.fixture
def program_site(r: R) -> Iterator[str]:  # noqa: F811
    secret = secrets.token_urlsafe(32)
    app = create_app(_Cache(r), secret=secret.encode(), principals=frozenset({"ace"}),
                     allowed_hosts=frozenset({"ui.example"}), control=DirectControl({DEV_BRIDGE: r.w}, principal="ace"),
                     programs=_pc(r))
    with _serve(app, secret) as url:
        yield url


@pytest.fixture
def browser() -> Iterator[Any]:
    with pw.sync_playwright() as p:
        try:
            br = p.chromium.launch()
        except Exception as e:  # noqa: BLE001
            pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
        pages: list[Any] = []

        def open_page(url: str, w: int = 390, h: int = 844) -> Any:
            pg = br.new_page(viewport={"width": w, "height": h})
            pg.errors, pg.navs = [], []
            pg.on("pageerror", lambda e: pg.errors.append(str(e)))
            pg.on("framenavigated", lambda f: pg.navs.append(f.url) if f == pg.main_frame else None)
            pg.goto(url)
            pg.wait_for_function("window.__hue_bridge_ui && window.__hue_bridge_ui.ready")
            pages.append(pg)
            return pg

        yield open_page
        for pg in pages:
            assert pg.errors == []
        br.close()


def _stays(pg: Any, note_sel: str, text: str) -> str:
    """Wait for the result words, then 3 s: the URL has not changed and nothing navigated. Returns the URL."""
    pg.wait_for_function("([s, t]) => { const n = document.querySelector(s); return n && !n.hidden && n.textContent.includes(t); }",
                         arg=[note_sel, text], timeout=15000)
    url, navs = pg.url, len(pg.navs)
    pg.wait_for_timeout(SETTLE_MS)
    assert pg.url == url and len(pg.navs) == navs, (url, pg.url, pg.navs)
    return str(url)


def _toast(pg: Any) -> tuple[str, bool]:
    return pg.inner_text("#toast .msg"), pg.locator("#toast .undo").is_visible()


def test_create_duplicate_delete_show_the_result_in_place(scene_site: str, browser: Any) -> None:
    pg = browser(scene_site + "/scenes/new?room=middle/82")
    pg.fill("#sceneform [name=name]", "card D scene")
    pg.click("#sceneform [data-act=save]")
    url = _stays(pg, "#sceneform .wnote", "Created on the bridge.")
    assert "/scenes/new" in url
    link = pg.locator("#sceneform .wnote a")
    assert link.inner_text() == "Open the new scene"
    href = link.get_attribute("href")
    assert re.fullmatch(r"/scenes/middle/[^/]+/edit", href or ""), href
    msg, undo = _toast(pg)
    assert msg == "Created card D scene" and undo and "receipt" not in msg  # no receipt id in the toast

    pg.goto(scene_site + href)
    pg.wait_for_function("window.__hue_bridge_ui && window.__hue_bridge_ui.ready")
    pg.click("#sceneform [data-act=dup]")
    url = _stays(pg, "#sceneform .wnote", "Duplicated.")
    assert url.endswith(href)
    dlink = pg.locator("#sceneform .wnote a")
    assert dlink.inner_text() == "Open the new scene" and dlink.get_attribute("href") != href
    msg, undo = _toast(pg)
    assert msg == "Duplicated" and undo

    pg.click("#sceneform [data-act=delsheet]")
    pg.fill("#delsheet [name=confirm]", "card D scene")
    pg.click("#delsheet button[type=submit]")
    url = _stays(pg, "#sceneform .wnote", "Deleted card D scene.")
    assert url.endswith(href) and pg.locator("#delsheet").is_hidden()
    back = pg.locator("#sceneform .wnote a")
    assert back.inner_text() == "Back to the room" and back.get_attribute("href") == "/room/middle/82"
    assert _toast(pg)[0] == "Deleted card D scene"  # a delete is never revertible: no Undo (receipt_contains_delete)
    assert pg.locator("#sceneform [data-act=save]").is_disabled()


def test_tab_stays_inside_the_delete_sheet(scene_site: str, browser: Any) -> None:
    pg = browser(scene_site + "/scenes/new?room=middle/82")
    pg.click("#sceneform [data-act=save]")
    pg.wait_for_selector("#sceneform .wnote a")
    pg.goto(scene_site + pg.locator("#sceneform .wnote a").get_attribute("href"))
    pg.wait_for_function("window.__hue_bridge_ui && window.__hue_bridge_ui.ready")
    pg.click("#sceneform [data-act=delsheet]")
    pg.fill("#delsheet [name=confirm]", "x")
    for key in ["Tab"] * 6 + ["Shift+Tab"] * 6:
        pg.keyboard.press(key)
        assert pg.evaluate("document.getElementById('delsheet').contains(document.activeElement)"), key


def test_program_install_stays_with_a_receipt_link_and_undo(program_site: str, browser: Any) -> None:
    q = urlencode({"g": "82", "b1_short_release": "toggle"})
    pg = browser(f"{program_site}/program/middle/{DIMMER}/plan?{q}")
    if pg.locator("#installform [name=ack]").count():
        pg.check("#installform [name=ack]")
    pg.click("#installform button[type=submit]")
    url = _stays(pg, "#installform .wnote", "Installed.")
    assert "/plan?" in url
    link = pg.locator("#installform .wnote a")
    assert link.inner_text() == "See the receipt"
    assert re.fullmatch(r"/automations/middle/receipt/\S+", link.get_attribute("href") or "")
    msg, undo = _toast(pg)
    assert msg == "Installed" and undo
    assert "receipt" not in pg.inner_text("#installform .wnote").replace("See the receipt", "")


def test_program_undo_lets_the_same_plan_install_again(program_site: str, browser: Any) -> None:
    """Undo uninstalls the program, so Install is live again and installs once more."""
    q = urlencode({"g": "82", "b1_short_release": "toggle"})
    pg = browser(f"{program_site}/program/middle/{DIMMER}/plan?{q}")
    if pg.locator("#installform [name=ack]").count():
        pg.check("#installform [name=ack]")
    btn = pg.locator("#installform button[type=submit]")
    btn.click()
    _stays(pg, "#installform .wnote", "Installed.")
    assert btn.is_disabled()  # this plan is installed
    pg.click("#toast .undo")
    _stays(pg, "#installform .wnote", "Undone: the program was uninstalled.")
    assert btn.is_enabled()
    btn.click()
    pg.wait_for_function("() => document.querySelector('#installform .wnote').textContent.startsWith('Installed.')",
                         timeout=15000)
    assert btn.is_disabled()
