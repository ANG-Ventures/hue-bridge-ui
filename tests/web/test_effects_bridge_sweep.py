"""Every GET page that takes `room=` / `light=` answers without a 5xx for a room and a light on EVERY bridge,
with effects switched on for one bridge only.

The engine behind the page is the real `hue_bridge_ui.control.effects.EffectsControl` over the real
`Allowlist.from_env` with HUE_BRIDGE_UI_EFFECTS_BRIDGES narrowed to Middle (unset = every writable bridge since
the default), with every fixture bridge writable. Only the per-bridge host engines are stubs (no stream,
no journal records): the refusal under test lives in `EffectsControl._engine`, not in the engines.
Routes are discovered from the app, so a new page with a `room` or `light` query param joins the sweep.
"""

from __future__ import annotations

import inspect
import json
import re
import secrets
import threading
from collections.abc import Iterator, Mapping
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest
from fastapi.routing import APIRoute
from fastapi.testclient import TestClient

from hue_bridge_ui.config import load
from hue_bridge_ui.control.effects import EffectsControl
from hue_bridge_ui.runtime import Runtime
from hue_bridge_ui.web import effects as fx
from hue_bridge_ui.web.app import create_app
from hue_bridge_ui.web.model import build_house
from hue_bridge_ui.writer.allowlist import Allowlist
from tests._fixtures import DEV_BRIDGE, HOUSE_ENV
from hue_bridge_ui.writer.errors import WriteRefused
from tests._fixtures import FIXTURES
from tests.web.test_web import _offline_root

BRIDGES = sorted(json.loads((d / "v1_full.json").read_text())["config"]["bridgeid"] for d in FIXTURES.iterdir())
PARAMS = ("room", "light")


class _Engine:
    """A host engine with nothing running: what `EffectsControl` reads for the allowlist, ops and op rows."""

    def __init__(self, bridge_id: str, allowlist: Allowlist) -> None:
        self.bridge_id = bridge_id
        self._lock = threading.RLock()
        self.v2 = SimpleNamespace(w=SimpleNamespace(allowlist=allowlist), journal=SimpleNamespace(records=list),
                                  store=SimpleNamespace(op=lambda op_id: None))


class _Obligations:
    def pending(self, eng: Any) -> list[dict[str, Any]]:
        return []

    def events(self, eng: Any) -> list[Mapping[str, Any]]:
        return []

    def restore(self, oid: str, principal: str) -> dict[str, Any]:
        raise AssertionError("no write on a GET page")

    def ack(self, oid: str, principal: str, why: str) -> None:
        raise AssertionError("no write on a GET page")


class _Sequences:
    """The bridge sequence service: an effects bridge with no sequence installed."""

    def sequences(self, bridge_id: str) -> list[dict[str, Any]]:
        return []

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(f"no write on a GET page ({name})")


class _Control:
    def writable(self) -> frozenset[str]:
        return frozenset(BRIDGES)


@pytest.fixture
def sweep(tmp_path: Path) -> Iterator[tuple[TestClient, Runtime, EffectsControl]]:
    allow = Allowlist.from_env({"HUE_BRIDGE_UI_WRITABLE_BRIDGES": ",".join(BRIDGES), "HUE_BRIDGE_UI_EFFECTS_BRIDGES": DEV_BRIDGE})
    assert allow.effects == frozenset({DEV_BRIDGE}) and allow.writable == frozenset(BRIDGES)
    ctl = EffectsControl({b: _Engine(b, allow) for b in BRIDGES}, tmp_path / "ui.db", _Obligations(),
                         sequences=_Sequences())
    assert ctl.bridges() == frozenset({DEV_BRIDGE})
    secret = secrets.token_urlsafe(32)
    (tmp_path / "secret").write_text(secret + "\n")
    env = {"HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"), "HUE_BRIDGE_UI_SOCKET": str(tmp_path / "s.sock"),
           "HUE_BRIDGE_UI_DB": str(tmp_path / "state.db")}
    settings = load({**HOUSE_ENV, **env}, offline=_offline_root(tmp_path, poison=False))
    with Runtime(settings) as rt:
        rt.start_offline(settings.offline)  # type: ignore[arg-type]
        app = create_app(rt, secret=secret.encode(), principals=frozenset({"ace"}),
                         allowed_hosts=frozenset({"ui.example"}), control=_Control(),  # type: ignore[arg-type]
                         effects=ctl)
        c = TestClient(app, base_url="https://ui.example", raise_server_exceptions=False,
                       headers={"x-hue-bridge-ui-secret": secret, "x-hue-bridge-ui-principal": "ace", "origin": "https://ui.example"})
        try:
            yield c, rt, ctl
        finally:
            c.close()
            ctl.close()


def _page_routes(c: TestClient) -> list[tuple[str, list[str]]]:
    """(path, query params among room/light/tab) for every GET page route that takes `room` or `light`."""
    out = []
    for r in c.app.routes:  # type: ignore[attr-defined]
        if not isinstance(r, APIRoute) or "GET" not in (r.methods or ()):
            continue
        params = list(inspect.signature(r.endpoint).parameters)
        if any(p in params for p in PARAMS):
            assert "{" not in r.path, f"{r.path}: extend the sweep to fill path params"
            out.append((r.path, params))
    return out


def _urls(c: TestClient, rt: Runtime) -> list[tuple[str, str]]:
    house = build_house(rt)
    urls = []
    for path, params in _page_routes(c):
        tabs = fx.TABS if "tab" in params else (None,)
        for b in house.bridges:
            refs = []
            if "room" in params:
                g = next(g for g in b.groups if g.type == "Room")
                refs.append(f"room={b.slug}/{g.id}")
            if "light" in params:
                refs.append(f"light={b.slug}/{b.lights[0].id}")
            for ref in refs:
                for t in tabs:
                    urls.append((b.id, f"{path}?{'tab=' + t + '&' if t else ''}{ref}"))
    return urls


def test_sweep_finds_the_pages(sweep: tuple[TestClient, Runtime, EffectsControl]) -> None:
    c, rt, _ = sweep
    paths = {p for p, _ in _page_routes(c)}
    assert {"/effects", "/scenes", "/scenes/new"} <= paths, paths
    assert {b.id for b in build_house(rt).bridges} == set(BRIDGES) and len(BRIDGES) == 4


def test_no_5xx_for_any_bridge(sweep: tuple[TestClient, Runtime, EffectsControl]) -> None:
    c, rt, _ = sweep
    urls = _urls(c, rt)
    assert {bid for bid, _ in urls} == set(BRIDGES)
    bad = [(u, r.status_code) for _, u in urls if (r := c.get(u)).status_code >= 500]
    assert not bad, bad


def test_non_effects_bridge_room_is_read_only(sweep: tuple[TestClient, Runtime, EffectsControl]) -> None:
    # the reported URL shape: /effects?tab=run&room=back/86 (Back bridge, effects on Middle only)
    c, rt, ctl = sweep
    house = build_house(rt)
    middle = house.bridge(DEV_BRIDGE)
    assert middle is not None
    for b in house.bridges:
        if b.id == DEV_BRIDGE:
            continue
        g = next(g for g in b.groups if g.type == "Room" and any(x.streamable for x in g.lights))
        for tab in ("run", "bridge"):
            r = c.get(f"/effects?tab={tab}&room={b.slug}/{g.id}")
            assert r.status_code == 200, (b.name, tab, r.text[:300])
            html = r.text
            assert 'id="fxrun"' not in html and 'id="fxseq"' not in html, (b.name, tab)
            assert ">Start<" not in html and ">Install<" not in html, (b.name, tab)
            line = re.findall(r'<p class="hint fxoff"[^>]*>(.*?)</p>', html)
            assert line == [f"Effects are switched on for {middle.name} only."], (b.name, tab, line)
        # a write to that bridge is still refused exactly as before (no widening)
        with pytest.raises(WriteRefused, match="bridge_not_effects"):
            ctl.sequences(b.id)
    # the effects bridge keeps its controls
    g = next(g for g in middle.groups if g.type == "Room" and any(x.streamable for x in g.lights))
    html = c.get(f"/effects?tab=run&room={middle.slug}/{g.id}").text
    assert 'id="fxrun"' in html and "fxoff" not in html
