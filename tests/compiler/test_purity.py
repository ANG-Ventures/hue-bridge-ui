"""`compile()` is PURE (under an I/O-blocking fixture).

Every golden (and every refusal case's view) is compiled while sockets, file opens, subprocess,
the wall clock and the random sources all raise. The view is built BEFORE the block. The
second test proves the fixture bites: the backend's own read path (`view()`) is blocked.
"""

from __future__ import annotations

import builtins
import io
import os
import random
import secrets
import socket
import subprocess
import time
from collections.abc import Iterator
from datetime import datetime
from typing import Any

import pytest

from hue_bridge_ui.backend import BridgeView, ReceiptSnapshot
from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.backend.hue_v1_rules import compiler as compiler_mod
from hue_bridge_ui.core.address import Address, Class, Resource
from hue_bridge_ui.core.receipts import OpKind, OpOutcome, Receipt, ReceiptOp
from hue_bridge_ui.core.tag import make_tag, place_tag
from hue_bridge_ui.model.automation import from_json
from tests.compiler.harness import bridge_now, load_goldens, resolve
from tests.compiler.test_refusals import FLIP, _foreign_loop_view
from tests.compiler.test_refusals import view as base_view


class IOBlocked(AssertionError):
    pass


def _boom(what: str) -> Any:
    def f(*a: object, **k: object) -> Any:
        raise IOBlocked(f"compile() did I/O: {what}")
    return f


@pytest.fixture
def no_io(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    for name in ("socket", "create_connection", "getaddrinfo"):
        monkeypatch.setattr(socket, name, _boom(f"socket.{name}"))
    monkeypatch.setattr(builtins, "open", _boom("open"))
    monkeypatch.setattr(io, "open", _boom("io.open"))
    monkeypatch.setattr(os, "open", _boom("os.open"))
    monkeypatch.setattr(subprocess, "Popen", _boom("subprocess"))
    for name in ("time", "monotonic", "perf_counter", "sleep"):
        monkeypatch.setattr(time, name, _boom(f"time.{name}"))
    monkeypatch.setattr(secrets, "token_hex", _boom("secrets"))
    monkeypatch.setattr(secrets, "randbits", _boom("secrets"))
    monkeypatch.setattr(random, "random", _boom("random"))
    monkeypatch.setattr(os, "urandom", _boom("urandom"))

    class _DT(datetime):
        @classmethod
        def now(cls, tz: Any = None) -> Any:
            raise IOBlocked("compile() read the clock")
    monkeypatch.setattr("datetime.datetime", _DT)
    yield


def _golden_inputs() -> list[tuple[str, Any, BridgeView]]:
    out = []
    for g in load_goldens():
        extra: dict[tuple[Class, str], Resource] = {}
        ids: dict[str, str] = {}
        for i, (sym, st) in enumerate((g.get("standins") or {}).items()):
            sid = str(900 + i)
            ids[sym] = sid
            spec = st if isinstance(st, dict) else {"type": st}  # `{type, modelid}`: golden 31's Tap
            extra[(Class.sensors, sid)] = Resource(Class.sensors, sid, {**spec, "name": sym, "state": {}})
        by = {}
        for sym in g.get("scenes") or {}:
            sid = f"Golden{sym}"
            ids[f"scene:{sym}"] = sid
            body = {"name": sym, "lights": ["8"], "owner": "key:web", "recycle": False,
                    "appdata": place_tag(Class.scenes, {}, make_tag())}
            extra[(Class.scenes, sid)] = Resource(Class.scenes, sid, body)
            op = ReceiptOp(Address(Class.scenes, sid), OpKind.create, None, body, OpOutcome.ok)
            by[("EC5EEDFFFEAF55DC", Class.scenes, sid)] = Receipt("rc", "EC5EEDFFFEAF55DC", "x", "", "ace", (op,))
        v = base_view(extra=extra)
        v = BridgeView(v.bridge_id, v.resources, v.capabilities, v.our_key_tokens, ReceiptSnapshot(by), v.localtime)
        src = from_json(resolve(g["source"], ids, bridge_now(v.localtime)))
        out.append((g["_file"], src, v))
    return out


INPUTS = _golden_inputs()


@pytest.mark.parametrize("name,src,v", INPUTS, ids=[x[0] for x in INPUTS])
def test_compile_is_pure_and_deterministic(no_io: None, name: str, src: Any, v: BridgeView) -> None:
    a = compiler_mod.compile_automation(src, v)
    b = compiler_mod.compile_automation(src, v)
    assert a == b


def test_refusal_path_is_pure_too(no_io: None) -> None:
    from hue_bridge_ui.backend import CompileError
    with pytest.raises(CompileError):
        compiler_mod.compile_automation(FLIP, _foreign_loop_view())


def test_fixture_bites(no_io: None) -> None:
    # positive control: the backend's read path (the I/O compile must NOT do) is blocked here
    class _Reader:
        def full(self) -> Any:
            socket.create_connection(("192.0.2.201", 443))

    class _W:
        bridge_id = "EC5EEDFFFEAF55DC"
        reader = _Reader()

    be = HueV1RulesBackend({"EC5EEDFFFEAF55DC": _W()})  # type: ignore[dict-item]
    with pytest.raises(IOBlocked):
        be.view("EC5EEDFFFEAF55DC")
    with pytest.raises(IOBlocked):
        open("/etc/hosts")
    with pytest.raises(IOBlocked):
        time.time()
