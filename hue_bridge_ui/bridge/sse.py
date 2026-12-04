"""CLIP v2 `/eventstream/clip/v2` consumer with reconnect (Reads).

Health is connection state plus the bridge's keepalive (`: hi` comment lines),
never event gaps.

**Measured (2026-10-25, GET-only probes on a real bridge):** the bridge sends exactly ONE
`: hi`, right after the response headers, and then only `id:`/`data:` frames for real
events. Over 900 s on a test bridge (110 events) there was one `: hi` and no other comment line;
there is no periodic keepalive. So:

* A connection is *proven healthy* when its `: hi` arrives. A connection that does not
  deliver `: hi` within `stall_after` (60 s) is **stalled**: `resync` + `sse_stalled` alert.
* Silence after a `: hi` is NOT evidence of a fault (an idle house sends nothing). A half-open
  TCP is found by TCP keepalive on the eventstream socket (client `KEEPALIVE_SOCKET_OPTIONS`,
  dead peer in <= ~35 s), which surfaces as a read error -> reconnect + `resync` like any
  other transport failure. Re-proving a quiet stream every `stall_after` cost the quiet
  bridges a full re-read per minute (measured 2026-11-07: two quiet bridges ~1 reconnect/min each).
* Backstop only: a proven stream silent for `reproof_after` (15 min) is re-proven (close,
  reconnect at once, demand a fresh `: hi`, `resync`). Counted in `idle_reproofs`, never in
  `reconnects` (which counts real errors/closes only). No alert unless the re-proof fails.
* Not connected (no `: hi`) for > `stall_after` -> `sse_disconnected` alert, once per outage.
"""

from __future__ import annotations

import json
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Protocol

from hue_bridge_ui.bridge.client import AlertHook

__all__ = [
    "KEEPALIVE",
    "SSEConsumer",
    "SSEHealth",
    "SSEState",
    "parse_stream",
]

KEEPALIVE = ": hi"
STALL_AFTER_S = 60.0
REPROOF_AFTER_S = 900.0


class SSEState(StrEnum):
    connecting = "connecting"
    connected = "connected"
    stalled = "stalled"
    disconnected = "disconnected"
    disabled = "disabled"
    offline = "offline"


@dataclass
class SSEHealth:
    state: SSEState = SSEState.connecting
    connected_at: float | None = None
    last_keepalive_at: float | None = None
    last_frame_at: float | None = None
    keepalives: int = 0
    events: int = 0
    reconnects: int = 0
    idle_reproofs: int = 0
    resyncs: int = 0
    stalls: int = 0
    last_error: str = ""

    def as_json(self, now: float) -> dict[str, Any]:
        def age(t: float | None) -> float | None:
            return None if t is None else round(now - t, 3)
        return {
            "state": self.state.value,
            "connected_for_s": age(self.connected_at),
            "keepalive_age_s": age(self.last_keepalive_at),
            "frame_age_s": age(self.last_frame_at),
            "keepalives": self.keepalives,
            "events": self.events,
            "reconnects": self.reconnects,
            "idle_reproofs": self.idle_reproofs,
            "resyncs": self.resyncs,
            "stalls": self.stalls,
            "last_error": self.last_error,
        }


def parse_stream(lines: Iterable[str]) -> Iterator[tuple[str, Any]]:
    """SSE lines -> `("keepalive", None)` | `("event", <decoded data>)`.

    A frame is the `data:` lines up to a blank line. Undecodable data is
    yielded as `("bad", text)` (never guessed at).
    """
    data: list[str] = []
    for raw in lines:
        line = raw.rstrip("\r")
        if line == "":
            if data:
                text = "\n".join(data)
                data = []
                try:
                    yield "event", json.loads(text)
                except ValueError:
                    yield "bad", text
            continue
        if line.startswith(":"):
            if line.startswith(KEEPALIVE):
                yield "keepalive", None
            continue
        if line.startswith("data:"):
            data.append(line[5:].lstrip(" "))
    if data:
        try:
            yield "event", json.loads("\n".join(data))
        except ValueError:
            yield "bad", "\n".join(data)


class StreamSource(Protocol):
    bridge_id: str

    def eventstream(self, read_timeout: float | None = ...,
                    first_line_timeout: float | None = ...) -> AbstractContextManager[Iterator[str]]: ...


EventSink = Callable[[str, dict[str, Any]], object]  # (bridge_id, one CLIP v2 event)
ResyncSink = Callable[[str, str], None]  # (bridge_id, reason)


def _noop_alert(kind: str, bridge_id: str, detail: str) -> None:
    return None


class _Idle(Exception):
    """No bytes for reproof_after on a proven stream: re-prove it (not a fault)."""


def _is_read_timeout(e: BaseException) -> bool:
    """A read-timeout expiry, not a dead peer. A TCP keepalive failure is `recv` -> `OSError(ETIMEDOUT)`, which
    Python raises as `TimeoutError` (== `socket.timeout`), so httpcore maps it to `ReadTimeout` too; only the
    errno in the cause chain tells them apart (a timeout expiry carries none)."""
    if "Timeout" not in type(e).__name__:
        return False
    seen: BaseException | None = e
    while seen is not None:
        if isinstance(seen, OSError) and seen.errno is not None:
            return False
        seen = seen.__cause__ or (None if seen.__suppress_context__ else seen.__context__)
    return True


class SSEConsumer:
    """One thread per bridge. `stop()` ends it; reconnects with capped backoff."""

    def __init__(self, source: StreamSource, on_event: EventSink, on_resync: ResyncSink, *,
                 alert: AlertHook = _noop_alert, stall_after: float = STALL_AFTER_S,
                 reproof_after: float = REPROOF_AFTER_S,
                 clock: Callable[[], float] = time.monotonic, backoff_max: float = 30.0) -> None:
        self.source = source
        self.bridge_id = source.bridge_id
        self.on_event = on_event
        self.on_resync = on_resync
        self.alert = alert
        self.stall_after = stall_after
        self.reproof_after = reproof_after
        self.clock = clock
        self.backoff_max = backoff_max
        self.health = SSEHealth()
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._down_since: float | None = None
        self._alerted_down = False
        self._got_hi = False

    def start(self) -> None:
        self._thread = threading.Thread(target=self.run, name=f"sse-{self.bridge_id}", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()

    def run(self) -> None:
        backoff = min(1.0, self.backoff_max)
        first = True
        while not self._stop.is_set():
            self.health.state = SSEState.connecting
            idle = False
            try:
                self.consume_once(resync=not first)
                backoff = min(1.0, self.backoff_max)
            except _Idle:
                idle = True
            except Exception as e:  # noqa: BLE001 - any transport failure: reconnect
                self.health.last_error = type(e).__name__
            first = False
            if self.health.state is not SSEState.stalled:
                self.health.state = SSEState.disconnected
            if self._stop.is_set():
                break
            if idle:
                continue  # re-prove at once: the next connection must deliver `: hi`
            self.health.reconnects += 1
            self._note_down()
            self._stop.wait(backoff)
            backoff = min(backoff * 2, self.backoff_max)

    def _note_down(self) -> None:
        now = self.clock()
        if self._down_since is None:
            self._down_since = now
        if not self._alerted_down and now - self._down_since > self.stall_after:
            self._alerted_down = True
            self.alert("sse_disconnected", self.bridge_id, f"no stream for >{self.stall_after:.0f}s")

    def consume_once(self, *, resync: bool) -> None:
        """One connection: read until idle, stall, close or stop. A reconnect emits `resync`."""
        self._got_hi = False
        with self.source.eventstream(read_timeout=self.reproof_after,
                                     first_line_timeout=self.stall_after) as lines:
            now = self.clock()
            self.health.state = SSEState.connected
            self.health.connected_at = now
            self.health.last_frame_at = now
            if resync:
                self._resync("reconnected")
            for kind, payload in parse_stream(self._watch(lines)):
                if self._stop.is_set():
                    return
                now = self.clock()
                if kind == "keepalive":
                    self._got_hi = True
                    self.health.last_keepalive_at = now
                    self.health.keepalives += 1
                    self._down_since = None  # proven: the outage (if any) is over
                    self._alerted_down = False
                elif kind == "event" and isinstance(payload, list):
                    for ev in payload:
                        if isinstance(ev, dict):
                            self.health.events += 1
                            self.on_event(self.bridge_id, ev)
            # the bridge closed the stream: run() reconnects and resyncs

    def _watch(self, lines: Iterator[str]) -> Iterator[str]:
        """Pass lines through; a read timeout is idle (proven stream) or a stall (no `: hi`)."""
        try:
            for line in lines:
                self.health.last_frame_at = self.clock()
                yield line
        except Exception as e:  # noqa: BLE001 - httpx.ReadTimeout and friends
            if not _is_read_timeout(e):
                raise
            if self._got_hi:
                self.health.idle_reproofs += 1
                raise _Idle() from None
            self.stalled(f"no keepalive within {self.stall_after:.0f}s of connect")
            raise

    def stalled(self, reason: str) -> None:
        self.health.state = SSEState.stalled
        self.health.stalls += 1
        self.alert("sse_stalled", self.bridge_id, reason)
        self._resync("stalled: " + reason)

    def _resync(self, reason: str) -> None:
        self.health.resyncs += 1
        self.on_resync(self.bridge_id, reason)
