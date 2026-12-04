"""Instrument (not shipped): bridge round trips per phase of start() and stop() on the fake bridge,
priced with the live latencies measured on a bridge (a read-time probe)."""
from __future__ import annotations

import time
from typing import Any

from tests.stream.test_engine import CANDLE, LIGHTS, PAL, erig  # noqa: F401
from tests.writer.conftest import wrig  # noqa: F401

LIVE = {"full": 0.46, "lights": 0.077, "light1": 0.015, "v2:entertainment_configuration": 0.2, "v2:light": 0.065,
        "v2:entertainment": 0.042, "appid": 0.006, "PUT": 0.08, "PUT_v2": 0.25, "POST_v2": 0.3, "DELETE_v2": 0.25}


def _wrap(r: Any) -> list[tuple[float, str]]:
    calls: list[tuple[float, str]] = []
    rd, sess = r.v2.w.reader, r.v2.w._session

    def hook(obj: Any, name: str, label: Any) -> None:
        real = getattr(obj, name)

        def f(*a: Any, **k: Any) -> Any:
            calls.append((time.monotonic(), label(*a)))
            return real(*a, **k)
        setattr(obj, name, f)
    hook(rd, "full", lambda: "full")
    hook(rd, "get_class", lambda c: "lights" if c == "lights" else "light1" if c.startswith("lights/") else c)
    hook(rd, "get_v2", lambda t, *_: f"v2:{t}")
    hook(rd, "application_id", lambda: "appid")
    hook(sess, "send", lambda m, *_: m)
    hook(sess, "send_v2", lambda m, *_: f"{m}_v2")
    return calls


def _price(calls: list[tuple[float, str]]) -> str:
    tot = sum(LIVE.get(k, 0.1) for _, k in calls)
    seq = [k for _, k in calls]
    return f"{len(calls)} calls, live-priced {tot:.2f} s: {seq}"


def test_roundtrips(erig: Any) -> None:  # noqa: F811
    r = erig
    r.eng._settle = 0.4  # production settle
    calls = _wrap(r)
    for spec in (PAL, CANDLE):
        calls.clear()
        op = r.eng.start(spec, LIGHTS, "ace", seed=1)
        print("\nSTART", type(spec).__name__, _price(calls))
        calls.clear()
        r.eng._runs[op].stop_evt.set()
        r.eng._runs[op].thread.join()
        calls.clear()
        r.eng.stop(op, "ace")
        print("STOP ", _price(calls))
