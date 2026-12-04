"""Pins from the room page and the room page's effect link.

A pin is a Hue Bridge UI preference (`hue_bridge_ui/prefs.py`), never a bridge write: the route sits behind the same write guard
as every other POST (same-origin + CSRF), answers for a read-only bridge too, and shares its store with
`python -m hue_bridge_ui pin`. Every POST here goes to Hue Bridge UI's own in-process app (TestClient), never to a bridge
(tests/test_exemptions.py APP_CLIENTS).
"""

from __future__ import annotations

import re
import secrets
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from hue_bridge_ui.config import load
from hue_bridge_ui.runtime import Runtime
from hue_bridge_ui.web.app import create_app
from hue_bridge_ui.web.model import build_house
from tests.web.test_effects_ui import FRONT, MIDDLE, FakeControl
from tests.web.test_web import _offline_root
from tests._fixtures import HOUSE_ENV


class Site:
    def __init__(self, c: TestClient, rt: Runtime, db: Path) -> None:
        self.c, self.rt, self.db = c, rt, db

    def get(self, path: str) -> str:
        r = self.c.get(path)
        assert r.status_code == 200, (path, r.text[:300])
        return str(r.text)

    def pin(self, ref: str, pinned: bool, **kw: Any) -> Any:
        return self.send(ref, {"pinned": pinned}, **kw)

    def send(self, ref: str, body: Any, **kw: Any) -> Any:
        """Hue Bridge UI's own pin route, in-process; never a bridge."""
        c = self.c
        url = f"/api/write/pin/{ref}"
        return c.post(url, json=body, **kw)


def _site(tmp_path: Path, control: Any) -> Iterator[Site]:
    secret = secrets.token_urlsafe(32)
    (tmp_path / "secret").write_text(secret + "\n")
    db = tmp_path / "state.db"
    env = {"HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"), "HUE_BRIDGE_UI_SOCKET": str(tmp_path / "s.sock"),
           "HUE_BRIDGE_UI_DB": str(db)}
    settings = load({**HOUSE_ENV, **env}, offline=_offline_root(tmp_path, poison=False))
    with Runtime(settings) as rt:
        rt.start_offline(settings.offline)  # type: ignore[arg-type]
        app = create_app(rt, secret=secret.encode(), principals=frozenset({"ace"}), allowed_hosts=frozenset({"ui.example"}),
                         pins=rt.prefs.pins, pin=rt.prefs.set, control=control)
        c = TestClient(app, base_url="https://ui.example",
                       headers={"x-hue-bridge-ui-secret": secret, "x-hue-bridge-ui-principal": "ace", "origin": "https://ui.example"})
        if control is not None:
            c.headers["x-hue-bridge-ui-csrf"] = c.get("/api/csrf").json()["csrf"]
        try:
            yield Site(c, rt, db)
        finally:
            c.close()


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Site]:
    yield from _site(tmp_path, FakeControl())  # writes Middle only: Front (slug backyard) is read-only


@pytest.fixture
def ro_site(tmp_path: Path) -> Iterator[Site]:
    yield from _site(tmp_path, None)  # no DirectControl: zero mutating routes


def _pinned_row(html: str) -> str:
    return html.split(">Pinned<", 1)[1].split('class="searchrow"', 1)[0]


def test_pin_and_unpin_through_the_route_shows_on_home(site: Site) -> None:
    assert "Pin a room from its page and it lives here" in site.get("/")
    room = site.get("/room/middle/82")
    assert re.search(r'<button type="button" class="pinbtn" data-pin="middle/82" aria-pressed="false">', room)
    r = site.pin("middle/82", True)
    assert r.status_code == 200 and r.json()["pinned"] is True, r.text
    assert site.rt.prefs.pins() == [(MIDDLE, "82")]
    assert 'href="/room/middle/82"' in _pinned_row(site.get("/"))
    assert re.search(r'class="pinbtn on" data-pin="middle/82" aria-pressed="true">.*Pinned on Home', site.get("/room/middle/82"))
    assert site.pin("middle/82", True).status_code == 200 and site.rt.prefs.pins() == [(MIDDLE, "82")]  # idempotent
    r = site.pin("middle/82", False)
    assert r.status_code == 200 and r.json()["pinned"] is False
    assert site.rt.prefs.pins() == []
    assert "Pin a room from its page and it lives here" in site.get("/")


def test_home_lists_pins_in_the_order_they_were_pinned(site: Site) -> None:
    for ref in ("middle/89", "middle/82"):
        assert site.pin(ref, True).status_code == 200
    row = _pinned_row(site.get("/"))
    assert row.index('href="/room/middle/89"') < row.index('href="/room/middle/82"')


def test_pin_works_on_a_read_only_bridge_and_sends_nothing_to_it(site: Site) -> None:
    g = next(g for g in build_house(site.rt).bridge(FRONT).groups if g.type == "Room")  # type: ignore[union-attr]
    room = site.get(f"/room/{g.bridge.slug}/{g.id}")
    assert "read-only" in room and f'data-pin="{g.bridge.slug}/{g.id}"' in room
    r = site.pin(f"{g.bridge.slug}/{g.id}", True)
    assert r.status_code == 200, r.text
    assert site.rt.prefs.pins() == [(FRONT, g.id)]
    assert f'href="/room/{g.bridge.slug}/{g.id}"' in _pinned_row(site.get("/"))


@pytest.mark.parametrize("headers", [{"x-hue-bridge-ui-csrf": "wrong"}, {"origin": "https://evil.example"}, {"origin": ""}])
def test_pin_route_has_the_write_guard(site: Site, headers: dict[str, str]) -> None:
    r = site.pin("middle/82", True, headers=headers)
    assert r.status_code == 403 and r.json()["code"] == "OWNERSHIP", r.text
    assert site.rt.prefs.pins() == []


@pytest.mark.parametrize("body", [{}, {"pinned": "yes"}, {"pinned": True, "extra": 1}, [True]])
def test_pin_route_refuses_a_bad_body(site: Site, body: Any) -> None:
    r = site.send("middle/82", body)
    assert r.status_code == 400 and r.json()["reason"] == "body_keys", r.text
    assert site.rt.prefs.pins() == []


@pytest.mark.parametrize("ref", ["middle/9999", "nowhere/82"])
def test_pin_route_404s_an_unknown_room(site: Site, ref: str) -> None:
    r = site.pin(ref, True)
    assert r.status_code == 404 and r.json()["reason"] == "unknown_group"
    assert site.rt.prefs.pins() == []


def test_cli_and_route_share_one_store(site: Site, monkeypatch: pytest.MonkeyPatch,
                                       capsys: pytest.CaptureFixture[str]) -> None:
    from hue_bridge_ui.runtime import main
    monkeypatch.setenv("HUE_BRIDGE_UI_DB", str(site.db))
    assert site.pin("middle/82", True).status_code == 200
    assert main(["pin", "ls"]) == 0 and f"{MIDDLE}/82" in capsys.readouterr().out
    assert main(["pin", "add", f"{MIDDLE}/89"]) == 0
    row = _pinned_row(site.get("/"))
    assert row.index('href="/room/middle/82"') < row.index('href="/room/middle/89"')
    assert site.pin("middle/89", False).status_code == 200
    assert main(["pin", "rm", f"{MIDDLE}/89"]) == 1  # the route already removed it from the same table


def test_without_control_there_is_no_pin_route_and_the_button_says_why(ro_site: Site) -> None:
    assert ro_site.pin("middle/82", True).status_code == 405
    assert ro_site.rt.prefs.pins() == []
    room = ro_site.get("/room/middle/82")
    assert "data-pin=" not in room and re.search(r'class="pinbtn" disabled aria-pressed="false" title="[^"]*hue_bridge_ui pin', room)


def test_room_with_no_streamable_light_disables_run_an_effect(site: Site) -> None:
    house = build_house(site.rt)
    dark = next(g for g in house.groups if g.lights and not any(lt.streamable for lt in g.lights))
    html = site.get(f"/room/{dark.bridge.slug}/{dark.id}")
    assert "/effects?tab=run&amp;room=" not in html
    assert re.search(r'<button type="button" class="pinbtn" disabled aria-describedby="nofx">.*Run an effect here</button>', html)
    assert f"No light in this {dark.type.lower()} can stream an effect." in html
    lit = next(g for g in house.groups if any(lt.streamable for lt in g.lights))
    assert f'href="/effects?tab=run&amp;room={lit.bridge.slug}/{lit.id}"' in site.get(f"/room/{lit.bridge.slug}/{lit.id}")
