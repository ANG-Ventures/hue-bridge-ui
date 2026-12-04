"""The offline TLS servers (`fakebridge.serve`, `recording_proxy.serve_proxy`) must not handshake on
the accept thread.

A full-suite run errored at the crig exit path: `recover_fresh()` opened a writer whose reader hit
`ConnectTimeout` against the loopback fake while the host ran at load 62-69. Both servers wrapped the
LISTENING socket, so `accept()` ran each TLS handshake inline on the one serve_forever thread: a
connection whose handshake stalls (a slow peer, a starved thread) delays the accept of every later
connection by its whole duration. A client with a bounded connect timeout then fails although the
server is up. The fix defers the handshake to the per-connection handler thread."""

from __future__ import annotations

import socket
import time
from pathlib import Path

import httpx
import pytest

from hue_bridge_ui.bridge.client import bridge_ssl_context
from tests._fixtures import DEV_BRIDGE
from tests.conftest import raw_dump
from tests.fakebridge import PKI, FakeBridge, serve, synthetic_key
from tests.harness.recording_proxy import RecordingProxy, make_reader, serve_proxy

CLIENT_TIMEOUT = 1.0  # stands in for the reader's connect timeout (10 s in product)
STALL = 3.0  # > CLIENT_TIMEOUT: the accept delay the loaded host produced


def _stalled_then_get(port: int, ca: Path, sni: str) -> float:
    """Open a TCP connection that never sends a ClientHello, then a real HTTPS GET with a bounded
    timeout. Returns the GET's elapsed seconds; raises httpx.ConnectTimeout if accept is blocked."""
    stall = socket.create_connection(("127.0.0.1", port))
    try:
        time.sleep(0.2)  # let the server's accept thread pick up the stalled connection first
        with httpx.Client(verify=bridge_ssl_context(ca), timeout=CLIENT_TIMEOUT) as c:
            t = time.monotonic()
            c.get(f"https://127.0.0.1:{port}/api/0/config", extensions={"sni_hostname": sni})
            return time.monotonic() - t
    finally:
        time.sleep(max(0.0, STALL - CLIENT_TIMEOUT))
        stall.close()


@pytest.mark.parametrize("which", ["fakebridge", "proxy"])
def test_a_stalled_handshake_does_not_block_the_next_accept(which: str, pki_dir: PKI, tmp_path: Path) -> None:
    ours = synthetic_key()
    fb = FakeBridge(raw_dump("192.0.2.201", ours, synthetic_key())[0], ours)
    sni = DEV_BRIDGE.lower()
    with serve(fb, pki_dir.leaf_cert, pki_dir.leaf_key) as bport:
        if which == "fakebridge":
            elapsed = _stalled_then_get(bport, pki_dir.ca, sni)
        else:
            key = tmp_path / "k"
            key.write_text(ours + "\n")
            reader = make_reader("127.0.0.1", DEV_BRIDGE, key, ca=pki_dir.ca, port=bport)
            px = RecordingProxy(DEV_BRIDGE, "127.0.0.1", bport, pki_dir.ca, reader, {}, tmp_path / "p.jsonl")
            with serve_proxy(px, pki_dir.leaf_cert, pki_dir.leaf_key) as pport:
                elapsed = _stalled_then_get(pport, pki_dir.ca, sni)
    assert elapsed < CLIENT_TIMEOUT
