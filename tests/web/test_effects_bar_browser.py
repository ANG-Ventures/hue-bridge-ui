"""Effects Run tab action bar in a real browser.

The bar's "is an effect running" is ONE state (`live` in app.js): rendered from the server's op on page load, set by
the Start answer, cleared by the Stop answer, and every Start / Stop (the bar's buttons, the toast's Undo and Run
again) goes through the same guarded pair. These drive the fixture house + a FakeEngine (no bridge) in headless
Chromium and count what reached the server. Skipped where Playwright or its Chromium is not installed.
"""

from __future__ import annotations

import secrets
import socket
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
from hue_bridge_ui.runtime import Runtime  # noqa: E402
from hue_bridge_ui.web import effects as fx  # noqa: E402
from hue_bridge_ui.web.app import RO_TEXT, create_app  # noqa: E402
from hue_bridge_ui.writer.errors import Code, WriteRefused  # noqa: E402
from tests.web.test_effects_ui import FRONT, MIDDLE, FakeControl, FakeEngine  # noqa: E402
from tests.web.test_web import _offline_root  # noqa: E402
from tests._fixtures import HOUSE_ENV

PAGE = "/effects?tab=run&room=middle/82"  # Sam's Closet: one streamable light (8)
BAR, GO, STOP = "#fxbar", "#fxbar [data-f=go]", "#fxbar [data-f=stop]"
TOAST_ACT = "#toast .undo"  # the toast's one action: Undo after Start, Run again after Stop


class Engine(FakeEngine):
    """FakeEngine with the stream engine's stop contract: an op that is no longer live answers `no_running_effect`
    (hue_bridge_ui/stream/engine.py StreamEngine.stop) instead of stopping twice. `end` is the effect ending by itself
    (stream dropped, taken over, restore failed); the delays hold a Start / Stop in flight."""

    def __init__(self) -> None:
        super().__init__()
        self.start_delay = 0.0
        self.stop_delay = 0.0
        self.extra: frozenset[str] = frozenset()  # bridges the engine lists that control does not write (read-only)

    def bridges(self) -> frozenset[str]:
        return super().bridges() | self.extra

    def start(self, bridge_id: str, lights: tuple[str, ...], spec: Any, principal: str) -> dict[str, Any]:
        time.sleep(self.start_delay)
        return super().start(bridge_id, lights, spec, principal)

    def stop(self, op_id: str, principal: str) -> dict[str, Any]:
        time.sleep(self.stop_delay)
        if self._op(op_id).get("state") not in fx.LIVE_STATES:
            self.calls.append(("stop", (op_id, principal)))
            raise WriteRefused(Code.MISSING, "no_running_effect", op_id)
        return super().stop(op_id, principal)

    def end(self, op_id: str, reason: str = "failed") -> None:
        self._op(op_id).update(state="closed", close_reason=reason, restore={lid: "ok" for lid in self._op(op_id)["lights"]})

    def count(self, kind: str) -> int:
        return sum(1 for c in self.calls if c[0] == kind)


class Site:
    def __init__(self, url: str, engine: Engine) -> None:
        self.url, self.engine = url, engine


def _port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return int(s.getsockname()[1])


@pytest.fixture
def site(tmp_path: Path) -> Iterator[Site]:
    secret = secrets.token_hex(16)
    (tmp_path / "secret").write_text(secret + "\n")
    env = {"HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"), "HUE_BRIDGE_UI_SOCKET": str(tmp_path / "s.sock"),
           "HUE_BRIDGE_UI_DB": str(tmp_path / "state.db")}
    settings = load({**HOUSE_ENV, **env}, offline=_offline_root(tmp_path, poison=False))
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
def page(site: Site) -> Iterator[Any]:
    with pw.sync_playwright() as p:
        try:
            br = p.chromium.launch()
        except Exception as e:  # noqa: BLE001  (no Chromium for this Playwright on this host)
            pytest.skip(f"no Chromium for Playwright: {str(e).splitlines()[0]}")
        pg = br.new_page(viewport={"width": 390, "height": 844})
        pg.errors = []
        pg.on("pageerror", lambda e: pg.errors.append(str(e)))
        pg.goto(site.url + PAGE)
        pg.wait_for_load_state("networkidle")
        try:
            yield pg
            assert pg.errors == []
        finally:
            br.close()


def _start(pg: Any) -> None:
    pg.click(GO)
    try:
        pg.wait_for_selector(f"{BAR}[data-state=running]", timeout=10000)
    except pw.TimeoutError:
        raise AssertionError(f"bar never ran: note={pg.inner_text(BAR + ' .wnote')!r} "
                             f"what={pg.inner_text(BAR + ' [data-f=what]')!r}") from None


def _settle(pg: Any, ms: int = 1500) -> None:
    pg.wait_for_timeout(ms)


def test_run_again_while_a_start_is_in_flight_starts_nothing(site: Site, page: Any) -> None:
    """The stop toast's Run again went straight to fxStart, past the bar's `busy || liveOp` guard."""
    _start(page)
    page.click(STOP)
    page.wait_for_selector(f"{BAR}[data-state=idle]", timeout=10000)
    assert page.inner_text(TOAST_ACT) == "Run again"
    site.engine.start_delay = 0.8
    page.click(GO)  # the bar's Start, held in flight
    page.click(TOAST_ACT)  # the toast's Run again, while that Start has not answered
    _settle(page)
    assert site.engine.count("start") == 2  # the first Start and the bar's restart; Run again sent nothing
    assert page.get_attribute(BAR, "data-state") == "running"


def test_undo_while_stop_and_restore_is_in_flight_sends_one_stop(site: Site, page: Any) -> None:
    """The start toast's Undo and the bar's Stop & restore both called /stop for the same op."""
    _start(page)
    assert page.inner_text(TOAST_ACT) == "Undo"
    site.engine.stop_delay = 0.8
    page.click(STOP)
    page.click(TOAST_ACT)
    _settle(page)
    assert site.engine.count("stop") == 1
    assert page.get_attribute(BAR, "data-state") == "idle"


def test_reload_while_an_effect_runs_shows_it_running(site: Site, page: Any) -> None:
    """Reload: the bar is rendered from the server's op, so a reload keeps Stop & restore."""
    _start(page)
    page.reload()
    page.wait_for_load_state("networkidle")
    assert page.get_attribute(BAR, "data-state") == "running"
    assert page.is_hidden(GO) and page.is_visible(STOP)
    assert page.inner_text(f"{BAR} [data-f=what]") == "Candle · running"
    page.click(STOP)
    page.wait_for_selector(f"{BAR}[data-state=idle]", timeout=10000)
    assert [c[1][0] for c in site.engine.calls if c[0] == "stop"] == ["op-1"]


def test_stop_of_an_effect_that_already_ended_settles_the_bar(site: Site, page: Any) -> None:
    """Ended by itself: Stop & restore on an op the engine already closed answers no_running_effect;
    the bar goes back to Start with words, instead of staying on "running" with Stop & restore."""
    _start(page)
    site.engine.end("op-1")
    page.click(STOP)
    page.wait_for_selector(f"{BAR}[data-state=idle]", timeout=10000)
    assert page.is_visible(GO) and page.is_hidden(STOP)
    assert page.inner_text(GO) == "Start Candle"
    assert page.inner_text(f"{BAR} .wnote") == "That effect had already ended. Nothing was sent."
    _start(page)  # and the bar starts again
    assert site.engine.count("start") == 2


PICK = "#fxrun [name=light]"


def test_after_stop_on_a_reloaded_page_the_picker_is_a_fresh_load(site: Site, page: Any) -> None:
    """Seen in production: start, reload, Stop & restore -> the bar read "<room> · 0 lights" with the light
    chip unchecked ("in effect" from the reload), so Start said "Pick at least one light"."""
    _start(page)
    page.reload()
    page.wait_for_load_state("networkidle")
    assert page.is_checked(PICK) is False  # rendered "in effect" while it runs
    page.click(STOP)
    page.wait_for_selector(f"{BAR}[data-state=idle]", timeout=10000)
    fresh = site.url + PAGE
    assert page.is_checked(PICK) and "in effect" not in page.inner_text("#fxrun .lightpick")
    who = page.inner_text(f"{BAR} [data-f=who]")
    page.goto(fresh)
    page.wait_for_load_state("networkidle")
    assert who == page.inner_text(f"{BAR} [data-f=who]") == "Sam's Closet · 1 light"
    _start(page)
    assert site.engine.count("start") == 2


def test_a_404_from_a_missing_stop_route_is_not_read_as_ended(site: Site, page: Any) -> None:
    """Only the engine's "no such op" (no_running_effect / unknown_op) settles the bar; a route
    404 says nothing about the effect, which still runs."""
    _start(page)
    page.route("**/api/write/effects/*/stop", lambda r: r.fulfill(status=404, content_type="application/json",
                                                                  body='{"detail": "Not Found"}'))
    page.click(STOP)
    _settle(page)
    assert page.get_attribute(BAR, "data-state") == "running" and page.is_visible(STOP)
    assert site.engine.count("stop") == 0


def test_a_read_only_page_sends_no_stop(site: Site, page: Any) -> None:
    """A read-only page (bridge the engine lists, control does not write) that renders an
    effect running follows the page's read-only state: Stop says so and sends nothing."""
    site.engine.extra = frozenset({FRONT})
    site.engine.op_list.append({"op_id": "op-ro", "residency": "host", "bridge_id": FRONT, "lights": ["2", "3"],
                                "spec": {"kind": "candle", "x": 0.5, "y": 0.4, "bri_lo": 60, "bri_hi": 200,
                                         "flicker_s": 0.5},
                                "state": "running", "reconnects": 0, "restore": {}, "close_reason": None,
                                "started_at": time.time(), "principal": "ace"})
    page.goto(site.url + "/effects?tab=run&room=backyard/82")
    page.wait_for_load_state("networkidle")
    assert page.get_attribute("#fxrun", "data-ro") == "1"
    assert page.get_attribute(BAR, "data-state") == "running"
    page.click(STOP)
    _settle(page, 600)
    assert site.engine.count("stop") == 0
    assert RO_TEXT in page.inner_text(f"{BAR} .wnote")
    assert page.get_attribute(BAR, "data-state") == "running"


def test_a_light_page_says_stop_restores_every_light_of_the_effect(site: Site, page: Any) -> None:
    """On a single-light page the bar named that light while Stop acts on the whole op."""
    page.goto(site.url + "/effects?tab=run&room=middle/85")  # Dotvz & Dgifulio: 27 + 16 stream
    page.wait_for_load_state("networkidle")
    _start(page)
    lights = list(site.engine.op_list[-1]["lights"])
    assert len(lights) == 2
    page.goto(site.url + f"/effects?tab=run&light=middle/{lights[0]}")
    page.wait_for_load_state("networkidle")
    assert page.get_attribute(BAR, "data-state") == "running"
    who, stop = page.inner_text(f"{BAR} [data-f=who]"), page.inner_text(STOP)
    assert who.startswith("2 lights: ") and stop == "Stop & restore all 2 lights", (who, stop)
    page.click(STOP)
    page.wait_for_selector(f"{BAR}[data-state=idle]", timeout=10000)
    assert page.inner_text(STOP) == "Stop & restore"
    # Run again starts the same 2 lights under a new op id; the bar still says so
    page.click(TOAST_ACT)
    page.wait_for_selector(f"{BAR}[data-state=running]", timeout=10000)
    assert page.inner_text(STOP) == "Stop & restore all 2 lights" and page.inner_text(f"{BAR} [data-f=who]") == who
