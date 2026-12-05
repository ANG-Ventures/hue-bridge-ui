"""The offline demo house (`setup --offline`, the README's "Try it without a bridge") says "Demo house", never
"read-only", and every refused control answers DEMO_TEXT in place. A real install with
`HUE_BRIDGE_UI_WRITABLE_BRIDGES=none` keeps the read-only words exactly.

Rendered pages: the offline runtime through `build_app` (`serve_offline`) and the production wiring over the
fake bridge with the off switch (`ro_app`). The browser half is tests/web/test_demo_house_browser.py.
"""

from __future__ import annotations

import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from hue_bridge_ui.web.app import DEMO_TEXT, RO_SETTINGS, RO_TEXT
from tests.web.test_device_settings import LIGHT_PAGE, ro_app  # noqa: F401  (fixture)
from tests.web.test_web import Served, serve_offline
from tests.writer.conftest import wrig  # noqa: F401  (fixture)
from tests.writer.test_controls_write_paths import live_app  # noqa: F401  (fixture ro_app's module needs)

# every page a demo visitor reaches from the nav. Left out: the programmer (/program/...) marks another app's
# rules "read-only" in any install, and /bridge/<b>/advanced is a read-only view by design; neither is about the
# demo having no bridge.
DEMO_PAGES = ["/", "/?f=all", "/room/middle/82", "/room/front/82", "/devices", "/devices/middle/light/8",
              "/devices/middle/motion/3", "/devices/front/wall/74", "/switches", "/scenes", "/scenes/new",
              "/scenes/new?room=middle/82&mode=current", "/scenes/middle/-LNyNJgLmKUDKXej/edit", "/effects",
              "/effects?tab=run&room=middle/82", "/effects?tab=run&light=middle/8", "/automations",
              "/automations?bridge=backyard", "/capacity"]


def _text(html: str) -> str:
    return re.sub(r"<[^>]+>", " ", html)


@pytest.fixture
def served(tmp_path: Path) -> Iterator[Served]:
    yield from serve_offline(tmp_path, poison=False)


@pytest.mark.parametrize("path", DEMO_PAGES)
def test_demo_pages_say_demo_house_and_never_read_only(served: Served, path: str) -> None:
    r = served.get(path)
    assert r.status_code == 200, path
    assert '<p class="ro-note demo">Demo house</p>' in r.text and 'data-demo="1"' in r.text, path
    assert not re.search(r"read.only", _text(r.text), re.I), re.findall(r".{0,60}read.only.{0,30}", _text(r.text), re.I)
    assert "ro-badge" not in r.text and RO_TEXT not in r.text and RO_SETTINGS not in r.text, path


def test_demo_notes_and_pin_answer_the_demo_sentence(served: Served) -> None:
    assert DEMO_TEXT in served.get("/effects?tab=run&room=middle/82").text  # the effects page's note
    assert DEMO_TEXT in served.get("/devices/middle/light/8").text  # beside the device settings it cannot take
    room = served.get("/room/middle/82").text
    pin = re.search(r'<button type="button" class="pinbtn[^"]*" data-pin="middle/82"[^>]*>', room)
    assert pin and 'data-ro="1"' in pin[0] and "disabled" not in pin[0], pin  # tappable; app.js answers DEMO_TEXT
    # the scene grid has its own in-place note for a refused recall
    assert re.search(r'<div class="scenegrid">.*?</div>\s*<p class="wnote"', room, re.S)


def test_real_read_only_install_keeps_the_read_only_words(ro_app: TestClient) -> None:  # noqa: F811
    """`HUE_BRIDGE_UI_WRITABLE_BRIDGES=none` over a (fake) bridge: unchanged, no demo wording."""
    home = ro_app.get("/").text
    assert '<p class="ro-note">ace · read-only</p>' in home
    rooms = re.findall(r'href="(/room/[^"]+)"', home)
    assert rooms
    pages = {p: ro_app.get(p).text for p in ("/", rooms[0], LIGHT_PAGE, "/automations", "/effects")}
    for p, html in pages.items():
        assert "Demo house" not in html and DEMO_TEXT not in html and "data-demo" not in html, p
    assert '<span class="ro-badge">read-only</span>' in pages[rooms[0]]
    assert '<span class="ro-badge">read-only</span>' in pages[LIGHT_PAGE] and RO_SETTINGS in pages[LIGHT_PAGE]
    assert RO_TEXT in pages["/automations"] and "<b>Read-only</b>" in pages["/automations"]
    assert "Effects are read-only here" in pages["/effects"]
    pin = re.search(r'<button type="button" class="pinbtn[^"]*"[^>]*>', pages[rooms[0]])
    assert pin and " disabled" in pin[0] and "data-pin" not in pin[0]  # the real install's pin stays disabled
