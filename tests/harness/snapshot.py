"""Paced whole-bridge reads, including stored scene bodies omitted by Hue's full response."""
from __future__ import annotations

import sys
import time
from collections.abc import Callable
from typing import Any, TypeVar

from hue_bridge_ui.bridge.client import BridgeError


def paced(fn: Any) -> Any:
    """Pace scene sweeps at ~8/s, backing off on the measured Middle HTTP 429 response."""
    for attempt in range(6):
        time.sleep(0.12)
        try:
            return fn()
        except BridgeError as e:
            if "429" not in str(e) or attempt == 5:
                raise
            time.sleep(1.0 * (attempt + 1))
    raise AssertionError("unreachable")


T = TypeVar("T")
_sleep = time.sleep
READ_BACKOFF = (1.0, 2.0)  # at most two retries: the rig -> Middle stalls in bursts
_TRANSPORT = ("Timeout", "unreachable")


def read_retry(label: str, fn: Callable[[], T]) -> T:
    """ONE idempotent read-only GET, retried at most twice (1 s, then 2 s) on a transport stall (timeout, unreachable).
    Never wrap a write or a readback that verifies a write in this. Every attempt's wall time goes to stderr."""
    for attempt, backoff in enumerate((*READ_BACKOFF, None)):
        t0 = time.monotonic()
        try:
            out = fn()
        except BridgeError as e:
            print(f"hue-bridge-ui-read {label} attempt={attempt} {time.monotonic() - t0:.3f}s {e}", file=sys.stderr)
            if backoff is None or not any(t in str(e) for t in _TRANSPORT):
                raise
            _sleep(backoff)
            continue
        print(f"hue-bridge-ui-read {label} attempt={attempt} {time.monotonic() - t0:.3f}s ok", file=sys.stderr)
        return out
    raise AssertionError("unreachable")


def snapshot(reader: Any, *, lightstates: bool = True) -> dict[str, Any]:
    full: dict[str, Any] = read_retry("full", reader.full)
    if lightstates:
        for rid, body in full["scenes"].items():
            one = paced(lambda: read_retry(f"scenes/{rid}", lambda: reader.get_class(f"scenes/{rid}")))
            if not isinstance(one, dict) or not isinstance(one.get("lightstates"), dict):
                raise RuntimeError(f"unproven:scene_lightstates:{rid}")
            full["scenes"][rid] = {**body, "lightstates": one["lightstates"]}
    return full
