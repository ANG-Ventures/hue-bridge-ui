"""`/api/events` under many open browsers (seen in production, 2026-10-27).

Live failure: the stream was a SYNC generator under StreamingResponse, so every open EventSource
pinned one of anyio's 40 threadpool tokens on `q.get(timeout=15)`; the same 40 tokens also run every
sync page route. With ~40 tabs/streams open through Caddy (measured: 38 fine, 45 -> the 46th stream
got headers (`open`) and then 0 bytes, /health 16 ms -> 1.65 s), a fresh page's stream never got a
token, so the tile never re-lit from the bridge event.

These tests run the real app on a real TCP socket under uvicorn, as the container does.
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Iterator
from pathlib import Path

import httpx
import pytest
import uvicorn

from hue_bridge_ui.config import load
from hue_bridge_ui.runtime import Runtime, build_app
from hue_bridge_ui.web.app import PRINCIPAL_HEADER, SECRET_HEADER
from hue_bridge_ui.web.events import light_frame
from tests._fixtures import HOUSE_ENV

B = "EC5EEDFFFEAF55DC"
HOLD = 48  # > anyio's default 40 threadpool tokens


def _wait(pred: object, t: float) -> bool:
    end = time.monotonic() + t
    while time.monotonic() < end:
        if pred():  # type: ignore[operator]
            return True
        time.sleep(0.02)
    return False


@pytest.fixture
def live(tmp_path: Path) -> Iterator[tuple[Runtime, str, dict[str, str]]]:
    secret = "s" * 32
    (tmp_path / "secret").write_text(secret)
    rt = Runtime(load({**HOUSE_ENV, "HUE_BRIDGE_UI_BRIDGES": f"{B}@127.0.0.1", "HUE_BRIDGE_UI_SECRET_FILE": str(tmp_path / "secret"),
                       "HUE_BRIDGE_UI_DB": str(tmp_path / "d.db")}))
    rt.cache.rebuild(B, {"lights": {"8": {"state": {"on": False, "bri": 254, "colormode": "ct", "ct": 366}}}},
                     classes=("lights",))
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    server = uvicorn.Server(uvicorn.Config(build_app(rt), fd=s.fileno(), log_level="warning",
                                           timeout_graceful_shutdown=1))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    assert _wait(lambda: server.started, 10)
    hdr = {"host": "ui.example", SECRET_HEADER: secret, PRINCIPAL_HEADER: "ace"}
    try:
        yield rt, f"http://127.0.0.1:{port}", hdr
    finally:
        rt.events.close()
        server.should_exit = True
        t.join(5)
        s.close()
        rt.close()


class _Reader:
    """One browser's EventSource: reads the raw stream on its own thread."""

    def __init__(self, base: str, hdr: dict[str, str]) -> None:
        self.buf = ""
        self.status = 0
        self._stop = threading.Event()
        self._c = httpx.Client(timeout=httpx.Timeout(30, read=30))
        self._t = threading.Thread(target=self._run, args=(base, hdr), daemon=True)
        self._t.start()

    def _run(self, base: str, hdr: dict[str, str]) -> None:
        try:
            with self._c.stream("GET", f"{base}/api/events", headers=hdr) as r:
                self.status = r.status_code
                for chunk in r.iter_text():
                    self.buf += chunk
                    if self._stop.is_set():
                        return
        except Exception:  # noqa: BLE001 - closed by the test
            return

    def close(self) -> None:
        self._stop.set()
        self._c.close()


def test_fresh_stream_relights_with_many_streams_open(live: tuple[Runtime, str, dict[str, str]]) -> None:
    rt, base, hdr = live
    held = [_Reader(base, hdr) for _ in range(HOLD)]
    try:
        assert _wait(lambda: sum(": hello" in r.buf for r in held) >= 40, 10)
        fresh = _Reader(base, hdr)
        # the fresh page must get its hello and then the frame of a bridge event within 3 s
        assert _wait(lambda: ": hello" in fresh.buf, 3), f"fresh stream got no bytes (status {fresh.status})"
        rt.events.publish([light_frame(B, "8", {"state": {"on": True, "bri": 200, "colormode": "ct", "ct": 300},
                                                 "_hue_bridge_ui": {"via": "sse", "event_id": "ev-cap"}})])
        assert _wait(lambda: "ev-cap" in fresh.buf, 3), "fresh stream never received the light frame"
        assert _wait(lambda: all("ev-cap" in r.buf for r in held), 3), "a held stream missed the frame"
        # page routes still answer while every stream is open
        t0 = time.monotonic()
        assert httpx.get(f"{base}/health", headers=hdr, timeout=10).status_code == 200
        assert time.monotonic() - t0 < 1.0
        fresh.close()
    finally:
        for r in held:
            r.close()


def test_closed_browsers_unsubscribe(live: tuple[Runtime, str, dict[str, str]]) -> None:
    """A closed tab must leave the fan-out (no dead subscriber per page load)."""
    rt, base, hdr = live
    rs = [_Reader(base, hdr) for _ in range(5)]
    assert _wait(lambda: rt.events.subscribers == 5, 5), rt.events.subscribers
    for r in rs:
        r.close()
    # disconnect is noticed on the next send at the latest; a frame forces one
    rt.events.publish([light_frame(B, "8", {"state": {"on": True}})])
    assert _wait(lambda: rt.events.subscribers == 0, 5), rt.events.subscribers
