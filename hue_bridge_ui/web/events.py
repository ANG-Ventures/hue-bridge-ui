"""Light-state fan-out to browsers (DESIGN.md "the tile re-lights from the bridge").

The runtime folds every CLIP v2 event into the cache, then calls `publish` with the resulting
v1 light rows. Each open `GET /api/events` stream holds a bounded queue; a slow or gone
browser loses frames (the next page load re-reads the cache), it never blocks the SSE thread.

A frame is the light as the CACHE now has it (on, bri, colour as sRGB hex), never the body of
a write: the UI re-lights from what the bridge reported, not from what was clicked.
"""

from __future__ import annotations

import asyncio
import json
import queue
import threading
from collections.abc import AsyncIterator, Callable, Mapping
from typing import Any

from hue_bridge_ui.web.colour import light_rgb

__all__ = ["Broadcaster", "light_frame"]


def light_frame(bridge_id: str, light_id: str, body: Mapping[str, Any]) -> dict[str, Any]:
    st = body.get("state") or {}
    meta = body.get("_hue_bridge_ui") or {}
    bri = st.get("bri")
    r, g, b = light_rgb(st)
    ct = st.get("ct")
    return {"k": f"{bridge_id}/{light_id}", "on": bool(st.get("on")),
            "bri": bri if isinstance(bri, int) and not isinstance(bri, bool) else 254,
            "rgb": "%02x%02x%02x" % (r, g, b), "mode": str(st.get("colormode") or ""),
            "ct": ct if isinstance(ct, int) and not isinstance(ct, bool) else None,
            "via": meta.get("via", "poll"), "ev": meta.get("event_id")}


class Broadcaster:
    def __init__(self, maxsize: int = 256) -> None:
        self._lock = threading.Lock()
        self._subs: list[queue.Queue[str | None]] = []
        self._maxsize = maxsize
        self._wakers: dict[int, Callable[[], object]] = {}
        self.published = 0

    def publish(self, frames: list[dict[str, Any]]) -> None:
        if not frames:
            return
        data = f"event: lights\ndata: {json.dumps(frames, separators=(',', ':'))}\n\n"
        with self._lock:
            subs = list(self._subs)
            self.published += 1
        for q in subs:
            try:
                q.put_nowait(data)
            except queue.Full:
                pass  # a stalled browser drops frames; it re-reads on the next load
            self._wake(q)

    def subscribe(self) -> queue.Queue[str | None]:
        q: queue.Queue[str | None] = queue.Queue(self._maxsize)
        with self._lock:
            self._subs.append(q)
        return q

    def unsubscribe(self, q: queue.Queue[str | None]) -> None:
        with self._lock:
            if q in self._subs:
                self._subs.remove(q)

    @property
    def subscribers(self) -> int:
        with self._lock:
            return len(self._subs)

    def close(self) -> None:
        with self._lock:
            subs = list(self._subs)
        for q in subs:
            try:
                q.put_nowait(None)
            except queue.Full:
                pass
            self._wake(q)

    async def stream(self, q: queue.Queue[str | None], *, keepalive_s: float = 15.0) -> AsyncIterator[str]:
        """Text chunks for one browser; a comment line every `keepalive_s` keeps proxies open.

        ASYNC on purpose: a sync generator under StreamingResponse holds one of anyio's
        40 threadpool tokens per open browser for the stream's whole life, so ~40 tabs starved every
        new stream (headers, then 0 bytes) and every sync page route. Here a stream costs no thread:
        `publish` (bridge SSE thread) wakes this coroutine via `call_soon_threadsafe`, and a closed
        browser cancels it, which runs `finally` and unsubscribes at once."""
        loop = asyncio.get_running_loop()
        ready = asyncio.Event()
        self._wakers[id(q)] = lambda: loop.call_soon_threadsafe(ready.set)
        try:
            yield ": hello\n\n"
            while True:
                try:
                    item = q.get_nowait()
                except queue.Empty:
                    ready.clear()
                    if not q.empty():  # a publish landed between get_nowait and clear
                        continue
                    try:
                        await asyncio.wait_for(ready.wait(), keepalive_s)
                    except TimeoutError:
                        yield ": ka\n\n"
                    continue
                if item is None:
                    return
                yield item
        finally:
            self._wakers.pop(id(q), None)
            self.unsubscribe(q)

    def _wake(self, q: queue.Queue[str | None]) -> None:
        w = self._wakers.get(id(q))
        if w is not None:
            try:
                w()
            except RuntimeError:
                pass  # its event loop is gone (server stopping): nothing to wake
