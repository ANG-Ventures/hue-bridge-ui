"""The effects product-under-test (`tests/e2e/fx_product.py`) as a real process on the loopback fake bridge: the live
gates' stop, kill and restart shapes offline (SIGTERM stops + restores and exits 0; SIGKILL at a boundary, then a product restart
reconciles), so a live run never debugs the harness."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from tests._fixtures import DEV_BRIDGE, HOUSE_ENV
from hue_bridge_ui.writer.writer import light_signature
from tests.stream.test_engine import LIGHTS, _seed_lights
from tests.writer.conftest import WRig, wrig  # noqa: F401  (fixture)

B = DEV_BRIDGE
CANDLE = {"kind": "candle", "colour": [0.52, 0.41], "band": [40, 254], "flicker_s": 0.1}


class P:
    def __init__(self, r: WRig, state: Path, kill_at: str | None = None) -> None:
        ck = r.tmp / "web.clientkey"
        ck.write_text("00" * 16)
        env = {**{k: v for k, v in os.environ.items() if not k.startswith(("HUE_BRIDGE_UI_", "PYTEST"))}, **HOUSE_ENV}
        env.update({"HUE_BRIDGE_UI_BRIDGES": f"{B}@127.0.0.1:{r.port}", f"HUE_BRIDGE_UI_KEYFILE_{B}": str(r.keyfile),
                    f"HUE_BRIDGE_UI_CLIENTKEYFILE_{B}": str(ck), "HUE_BRIDGE_UI_CA": str(r.pki.ca), "HUE_BRIDGE_UI_WRITABLE_BRIDGES": B,
                    "HUE_BRIDGE_UI_EFFECTS_BRIDGES": B,  # a fresh interpreter: tests/conftest.py's house defaults never ran
                    "HUE_BRIDGE_UI_FX_FAKE_TRANSPORT": "1", "HUE_BRIDGE_UI_DB": str(state / "cache.db"), "HUE_BRIDGE_UI_SSE": "0"})
        if kill_at:
            env["HUE_BRIDGE_UI_TEST_KILL_AT"] = kill_at
        state.mkdir(exist_ok=True)
        self.proc = subprocess.Popen([sys.executable, "-m", "tests.e2e.fx_product", str(state)], env=env, text=True,
                                     stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
        self.hello = self.line()

    def line(self) -> dict[str, Any]:
        assert self.proc.stdout is not None
        ln = self.proc.stdout.readline()
        if not ln:
            raise AssertionError(f"product exited rc={self.proc.wait(5)}: {self.proc.stderr.read()[-3000:]}")  # type: ignore[union-attr]
        return dict(json.loads(ln))

    def do(self, cmd: str, **kw: Any) -> dict[str, Any]:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps({"cmd": cmd, **kw}) + "\n")
        self.proc.stdin.flush()
        return self.line()


def _wait(proc: subprocess.Popen[str], timeout: float = 20) -> int:
    """`proc.wait`, but a product still running at the deadline is made to dump every thread's stack (faulthandler on
    SIGUSR1, `tests/e2e/fx_product.py`) and the dump is the failure message: a hang shows where it is."""
    try:
        return proc.wait(timeout)
    except subprocess.TimeoutExpired:
        proc.send_signal(signal.SIGUSR1)
        time.sleep(2)
        proc.kill()
        _, err = proc.communicate(timeout=10)
        raise AssertionError(f"product pid {proc.pid} still running {timeout} s after the signal; its stacks:\n"
                             f"{err[-12000:]}") from None


def _sig(r: WRig) -> dict[str, Any]:
    return {x: light_signature(r.fb.dump["lights"][x]["state"]) for x in LIGHTS}


def test_product_start_interlock_sigterm_restores(wrig: WRig) -> None:
    pre = _seed_lights(wrig.fb)
    p = P(wrig, wrig.tmp / "fx")
    assert p.hello["ready"]
    rc8 = p.do("set_light", light="8", state={"bri": 151})
    op = p.do("start", spec=CANDLE, lights=LIGHTS, seed=1)["op"]
    assert p.do("set_light", light="23", state={"bri": 10})["refused"] == "HOST_OP_ACTIVE"
    assert p.do("revert", receipt=rc8["receipt"])["refused"] == "HOST_OP_ACTIVE"
    assert p.do("status")["health_effects_open"] == {B: 1}
    for x in LIGHTS:
        wrig.fb.dump["lights"][x]["state"].update({"on": True, "bri": 3})
    t0 = time.monotonic()
    p.proc.send_signal(signal.SIGTERM)
    rc = _wait(p.proc)
    assert rc == 0 and time.monotonic() - t0 < 20, p.proc.stderr.read()[-3000:]  # type: ignore[union-attr]
    assert _sig(wrig) == {**pre, "8": {**pre["8"], "bri": 151}}  # restored to the pre-image (8 had our 151)
    again = P(wrig, wrig.tmp / "fx")
    o = again.do("op", op=op)["op"]
    assert o["close_reason"] == "stopped" and again.hello["open_after_reconcile"] == 0
    assert again.do("gc")["left"] == []
    again.proc.send_signal(signal.SIGTERM)
    _wait(again.proc)


@pytest.mark.parametrize("boundary,declared", [("after_intent", "recovered"), ("start_sent", "interrupted"),
                                               ("running", "interrupted"), ("after_stop_put", "interrupted"),
                                               ("restore_1", "interrupted")])
def test_product_kill9_then_restart_reconciles(wrig: WRig, boundary: str, declared: str) -> None:
    pre = _seed_lights(wrig.fb)
    p = P(wrig, wrig.tmp / "fx", kill_at=boundary)
    p.do  # noqa: B018
    assert p.proc.stdin is not None
    p.proc.stdin.write(json.dumps({"cmd": "start", "spec": CANDLE, "lights": LIGHTS, "seed": 2}) + "\n")
    p.proc.stdin.flush()
    if boundary in ("after_stop_put", "restore_1"):
        op = p.line()["op"]
        # REST shows the pre-image while streaming; a third party's change here would be skipped_stale
        p.proc.stdin.write(json.dumps({"cmd": "stop", "op": op}) + "\n")
        p.proc.stdin.flush()
    assert _wait(p.proc) == -signal.SIGKILL
    again = P(wrig, wrig.tmp / "fx")  # the product's startup reconciler, nothing else
    try:
        assert again.hello["open_after_reconcile"] == 0
        closed = [json.loads(ln)["payload"] for ln in (wrig.tmp / "fx" / B / "host_ops.jsonl").read_text().splitlines()
                  if json.loads(ln)["kind"] == "effect_closed"]
        assert closed[-1]["close_reason"] == declared
        assert all(c["status"] != "active" for c in wrig.fb.v2_configs.values())
        if declared == "interrupted":
            assert _sig(wrig) == pre
    finally:
        again.proc.send_signal(signal.SIGTERM)
        _wait(again.proc)


def test_product_refused_start_releases_the_journal_and_exits(wrig: WRig) -> None:
    """A start refused as `restore_pending:<light>` leaves no op, keeps the
    product serving, and on SIGTERM / stdin EOF the process exits 0 and releases the journal: the next product opens
    it (no JournalLocked). The obligation comes from a disconnected run whose light 23 matches no frame we sent."""
    _seed_lights(wrig.fb)
    p = P(wrig, wrig.tmp / "fx")
    op = p.do("start", spec=CANDLE, lights=LIGHTS, seed=1)["op"]
    p.do("fault", blackhole=True, refuse=99)
    for c in wrig.fb.v2_configs.values():  # the bridge times the stream out (T_bridge), as live
        c["status"] = "inactive"
        c.pop("active_streamer", None)
    deadline = time.monotonic() + 30
    while p.do("op", op=op)["op"]["state"] != "reconnecting" and time.monotonic() < deadline:
        time.sleep(0.2)
    assert p.do("op", op=op)["op"]["state"] == "reconnecting"
    wrig.fb.dump["lights"]["23"]["state"].update({"on": True, "bri": 7, "colormode": "ct", "ct": 222})  # a house write
    p.proc.send_signal(signal.SIGTERM)
    assert _wait(p.proc) == 0
    for ending in ("eof", "sigterm"):
        q = P(wrig, wrig.tmp / "fx")
        owed = [o["light"] for o in q.do("obligations")["obligations"]]
        assert owed == ["23"], owed
        out = q.do("start", spec=CANDLE, lights=LIGHTS, seed=2)
        assert out == {"refused": "SLOT_BUSY", "reason": "restore_pending", "detail": "23"}, out
        assert q.do("status")["open"] == [] and q.proc.poll() is None  # refused, nothing open, still serving
        if ending == "eof":
            assert q.proc.stdin is not None
            q.proc.stdin.close()
        else:
            q.proc.send_signal(signal.SIGTERM)
        assert _wait(q.proc) == 0, q.proc.stderr.read()[-2000:]  # type: ignore[union-attr]
    last = P(wrig, wrig.tmp / "fx")  # the journal was released: a fresh product opens it
    try:
        assert last.hello["ready"] and last.hello["open_after_reconcile"] == 0
    finally:
        last.proc.send_signal(signal.SIGTERM)
        _wait(last.proc)
