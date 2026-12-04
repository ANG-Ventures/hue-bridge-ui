"""Test-only stand-in for `hue_bridge_ui.stream.transport.DtlsStream`. It lives under
`tests/`, which `.dockerignore` keeps out of the image (asserted by tests/stream/test_engine.py).

    blackhole = True       sends raise TransportError and nothing is "delivered" (a dropped stream)
    refuse_handshake = N   the next N connects fail (reconnect exhaustion when N is large)
"""

from __future__ import annotations

import threading

from hue_bridge_ui.stream.transport import TransportError


class FaultyTransport:
    def __init__(self, hub: Hub) -> None:
        self.hub = hub
        self.closed = False

    def connect(self, timeout: float) -> float:
        with self.hub.lock:
            self.hub.connects += 1
            if self.hub.refuse_handshake > 0:
                self.hub.refuse_handshake -= 1
                raise TransportError("handshake refused (fault)")
        return 0.0

    def send(self, data: bytes) -> None:
        with self.hub.lock:
            if self.closed:
                raise TransportError("closed")
            if self.hub.blackhole:
                self.hub.dropped += 1
                raise TransportError("blackhole (fault)")
            self.hub.packets.append(data)

    def close(self) -> None:
        self.closed = True


class Hub:
    """Every transport the factory made shares this hub (one bridge)."""

    def __init__(self) -> None:
        self.lock = threading.Lock()
        self.packets: list[bytes] = []
        self.connects = 0
        self.dropped = 0
        self.blackhole = False
        self.refuse_handshake = 0
        self.made: list[FaultyTransport] = []

    def factory(self) -> FaultyTransport:
        t = FaultyTransport(self)
        self.made.append(t)
        return t
