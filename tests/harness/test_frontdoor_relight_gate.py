"""Offline proofs for the front-door relight gate's own rails.

No browser, no bridge, no Hue Bridge UI: the bridge readback, Hue Bridge UI's write API, the browser and the
held streams are stand-ins on one fake light. What is proven is the gate's control flow:
restoration runs from the outer `finally` without the browser, a run counts only within the
deadline and with every held stream live, and the harness has no CERT_NONE.
"""

from __future__ import annotations

import contextlib
import ssl
import subprocess
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from tests.harness import frontdoor_relight_gate as g

START = {"on": False, "bri": 120, "colormode": "xy", "xy": [0.3, 0.3], "ct": None}


class World:
    def __init__(self) -> None:
        self.light = dict(START)
        self.api_writes: list[dict[str, Any]] = []
        self.relit_s = 0.4
        self.held = (3, 3)


class FakePage:
    def __init__(self, w: World) -> None:
        self.w = w

    def cmd(self, method: str, deadline: float = 45, **params: Any) -> dict[str, Any]:
        return {}

    def js(self, expr: str) -> Any:
        if ".orb').click()" in expr:
            self.w.light["on"] = not self.w.light["on"]
        return ""

    def wait(self, expr: str, t: float, step: float = 0.05) -> float | None:
        return 0.01 if "readyState" in expr else self.w.relit_s

    def kill(self) -> None:
        pass


class FakeHolder:
    def __init__(self, w: World, n: int) -> None:
        self.w, self.n, self.calls = w, n, 0
        self.frames: list[float] = []

    def wait_ready(self, t: float) -> int:
        return self.n

    def live(self) -> int:
        v = self.w.held[self.calls % 2]
        self.calls += 1
        return v

    def close(self) -> None:
        pass


@pytest.fixture
def world(monkeypatch: pytest.MonkeyPatch) -> Iterator[World]:
    w = World()

    def front_write(body: dict[str, Any]) -> int:
        w.api_writes.append(body)
        w.light.update(body)
        return 200

    @contextlib.contextmanager
    def launch(args: list[str]) -> Iterator[Any]:
        class B:
            def page_ws(self) -> str:
                return "ws://fake"
        yield B()

    monkeypatch.setattr(g, "key", lambda: "k")
    monkeypatch.setattr(g, "bridge_light", lambda k: {f: w.light.get(f) for f in g.FIELDS})
    monkeypatch.setattr(g, "front_write", front_write)
    monkeypatch.setattr(g, "launch", launch)
    monkeypatch.setattr(g, "Page", lambda ws: FakePage(w))
    monkeypatch.setattr(g, "Holder", lambda n: FakeHolder(w, n))
    monkeypatch.setattr(time, "sleep", lambda s: None)
    yield w


def test_clean_runs_pass(world: World) -> None:
    assert g.main(["--runs", "3", "--hold", "3"]) == 0
    assert world.light == START


def test_cdp_failure_after_first_toggle_still_restores_and_fails(world: World) -> None:
    def fault(i: int, p: Any) -> None:
        raise ConnectionError("WebSocketConnectionClosedException: socket is already closed")

    assert g.main(["--runs", "3", "--hold", "3"], fault=fault) == 1
    assert world.light["on"] is True or world.api_writes  # the toggle changed it; restore wrote back
    assert world.light == START
    assert world.api_writes, "restoration went through Hue Bridge UI's write API, not the dead page"


def test_late_relight_is_not_counted(world: World) -> None:
    world.relit_s = 3.2  # observed after the deadline: wait() reports the real elapsed time
    assert g.main(["--runs", "2", "--hold", "3", "--within", "3.0"]) == 1


def test_run_without_all_held_streams_live_is_not_counted(world: World) -> None:
    world.held = (3, 2)  # one held stream died during the run
    assert g.main(["--runs", "2", "--hold", "3"]) == 1
    world.held = (0, 0)
    assert g.main(["--runs", "2", "--hold", "3"]) == 1


def test_no_cert_none_and_bridge_ctx_requires_pinned_cert(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    src = Path(g.__file__).read_text()
    assert "CERT_NONE" not in src
    ctx = g.bridge_ctx()
    assert ctx.verify_mode == ssl.CERT_REQUIRED and ctx.check_hostname is False
    assert g.BRIDGE_CA.is_file()
    # FRONT_CA defaults to a file only the client host has; mint a throwaway CA so this runs on every host.
    ca = tmp_path / "front-ca.pem"
    subprocess.run(
        ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:prime256v1",
         "-nodes", "-keyout", str(tmp_path / "front-ca.key"), "-out", str(ca), "-days", "1",
         "-subj", "/CN=hue-bridge-ui test front CA"],
        check=True, capture_output=True,
    )
    monkeypatch.setattr(g, "FRONT_CA", ca)
    # Python >= 3.13 sets VERIFY_X509_STRICT by default; force it on so the clear is proven on 3.12 too.
    real = ssl.create_default_context

    def strict_default(*a: Any, **kw: Any) -> ssl.SSLContext:
        c = real(*a, **kw)
        c.verify_flags |= ssl.VERIFY_X509_STRICT
        return c

    monkeypatch.setattr(ssl, "create_default_context", strict_default)
    fctx = g.front_ctx()
    assert fctx.check_hostname is True
    assert fctx.verify_mode == ssl.CERT_REQUIRED
    assert not fctx.verify_flags & ssl.VERIFY_X509_STRICT
