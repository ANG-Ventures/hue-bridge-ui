"""The PRODUCT under test for the stream live gates: a test build of the Hue Bridge UI
effects path, run as its own process so the gates can SIGTERM it, SIGKILL it and restart it.

    python -m tests.e2e.fx_product <state dir>       (env as the product: HUE_BRIDGE_UI_BRIDGES, HUE_BRIDGE_UI_KEYFILE_<id>,
                                                      HUE_BRIDGE_UI_CLIENTKEYFILE_<id>, HUE_BRIDGE_UI_WRITABLE_BRIDGES, ...)

Everything that writes is product code: `Runtime` + `BridgeWriter` + `open_engine` (startup reconcile) +
`StreamEngine` + `DirectControl`. The test build differs from the image in exactly three places, all here under
`tests/` (absent from the image, asserted by tests/stream/test_engine.py):
  * the mutating session goes through the run's recording proxy (`HUE_BRIDGE_UI_FX_WRITE_VIA=host:port:ca`);
  * the transport factory is wrapped by `FaultDtls` (blackhole / refuse-handshake on command);
  * `HUE_BRIDGE_UI_TEST_KILL_AT=<boundary>` SIGKILLs this process at that named engine boundary.
Commands: one JSON object per line on stdin, one JSON answer per line on stdout. SIGTERM = the product's own
shutdown path (`Runtime.close` -> stop + restore every op), then exit 0.
"""

from __future__ import annotations

import faulthandler
import json
import os
import queue
import signal
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

from hue_bridge_ui.bridge.client import DEFAULT_CA, keyfile_from_env
from hue_bridge_ui.config import load
from hue_bridge_ui.model.effects import effect_from_json
from hue_bridge_ui.runtime import Runtime
from hue_bridge_ui.stream.service import e9_host, open_engine
from hue_bridge_ui.stream.transport import Transport, TransportError
from hue_bridge_ui.writer.allowlist import Allowlist
from hue_bridge_ui.writer.errors import WriteRefused
from hue_bridge_ui.writer.writer import BridgeWriter

FAULT = {"blackhole": False, "refuse": 0}


class FaultDtls:
    """Wraps the real DtlsStream. Blackhole: nothing reaches the socket (the wire counter proves it); a handshake
    during it takes its whole timeout and fails, as a lost flight does."""

    def __init__(self, inner: Transport) -> None:
        self.inner = inner

    def connect(self, timeout: float) -> float:
        if FAULT["refuse"] > 0 or FAULT["blackhole"]:
            FAULT["refuse"] = max(0, FAULT["refuse"] - 1)
            time.sleep(timeout if os.environ.get("HUE_BRIDGE_UI_FX_FAKE_TRANSPORT") != "1" else 0.05)
            raise TransportError("handshake refused (test fault)")
        return self.inner.connect(timeout)

    def send(self, data: bytes) -> None:
        if FAULT["blackhole"]:
            raise TransportError("blackhole (test fault)")
        self.inner.send(data)

    def close(self) -> None:
        if FAULT["blackhole"]:  # a blackholed close_notify never reaches the wire: drop the socket silently
            raw = getattr(getattr(self.inner, "_sock", None), "_socket", None)
            if raw is not None:
                raw.close()
                return
        self.inner.close()


class _Loopback:
    """`HUE_BRIDGE_UI_FX_FAKE_TRANSPORT=1` (the offline smoke on the fake bridge only): no DTLS, datagrams counted."""
    sent = 0

    def connect(self, timeout: float) -> float:
        return 0.0

    def send(self, data: bytes) -> None:
        _Loopback.sent += 1

    def close(self) -> None:
        pass


def _wrap(factory: Callable[[], Transport]) -> Callable[[], Transport]:
    if os.environ.get("HUE_BRIDGE_UI_FX_FAKE_TRANSPORT") == "1":
        return lambda: FaultDtls(_Loopback())
    return lambda: FaultDtls(factory())


def _kill_at(name: str) -> None:
    if os.environ.get("HUE_BRIDGE_UI_TEST_KILL_AT") == name:
        print(json.dumps({"killed_at": name}), flush=True)
        os.kill(os.getpid(), signal.SIGKILL)


def _kill_after_start_lands(w: BridgeWriter) -> None:
    """kill9 "start PUT sent, response lost": the bridge has applied {action: start}; the product dies before it reads
    the answer (test build only)."""
    sess = w._session  # noqa: SLF001
    real = sess.send_v2

    def send_v2(method: str, path: str, body: Any = None) -> dict[str, Any]:
        out = real(method, path, body)
        if body == {"action": "start"}:
            _kill_at("start_sent")
        return out
    sess.send_v2 = send_v2  # type: ignore[method-assign]


def main() -> int:
    faulthandler.register(signal.SIGUSR1, all_threads=True)  # a test whose wait times out dumps every stack here
    state = Path(sys.argv[1])
    settings = load()
    rt = Runtime(settings)
    bid = settings.bridges[0].bridge_id
    host, _, port = settings.bridges[0].ip.partition(":")
    via = None
    if os.environ.get("HUE_BRIDGE_UI_FX_WRITE_VIA"):
        vh, vp, vca = os.environ["HUE_BRIDGE_UI_FX_WRITE_VIA"].split(":", 2)
        via = (vh, int(vp), Path(vca))
    allow = Allowlist.from_env(settings.env)
    jdir = state / bid  # the runtime's own layout (`Runtime.open_writers`), so a previous release opens it
    w = BridgeWriter.open(host, bid, keyfile_from_env(bid, settings.env), journal=jdir / "journal.jsonl",
                          db=jdir / "receipts.db", allowlist=allow, ca_path=settings.ca_path or DEFAULT_CA,
                          port=int(port or 443), write_via=via, alert=rt.alert)
    rt.writers[bid] = w
    if os.environ.get("HUE_BRIDGE_UI_TEST_KILL_AT") == "start_sent":
        _kill_after_start_lands(w)
    fx = open_engine(w, jdir, jdir / "receipts.db", settings.env, alert=rt.alert, transport_wrap=_wrap,
                     boundary=_kill_at)
    assert fx is not None, "effects not enabled: clientkey / effects_bridges"
    rt.effects[bid] = fx
    v2, eng = fx
    lock = threading.RLock()  # the SIGTERM handler runs on the main thread, which may hold it

    def term(*_: Any) -> None:
        t0 = time.monotonic()
        with lock:
            rt.close()
        # raw fd write: the handler may interrupt the main thread inside a buffered stdout write (reentrant print)
        os.write(1, (json.dumps({"sigterm_done_s": round(time.monotonic() - t0, 3)}) + "\n").encode())
        os._exit(0)
    signal.signal(signal.SIGTERM, term)
    # The main thread never blocks in a stdin read: a SIGTERM that lands after the interpreter's last signal check
    # but before read() starts is caught by the C handler and its Python handler then waits for the next stdin line,
    # which a test that has just sent SIGTERM never writes (a 20 s hang in tests/stream/test_fx_product.py). A thread
    # reads stdin; the main thread waits on the queue with a timeout, so a pending handler runs within 0.2 s.
    stdin_q: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        for ln in sys.stdin:
            stdin_q.put(ln)
        stdin_q.put(None)
    threading.Thread(target=pump, name="stdin", daemon=True).start()
    print(json.dumps({"ready": True, "pid": os.getpid(), "open_after_reconcile": len(v2.store.open_ops()),
                      "alerts": list(rt.alerts)}), flush=True)
    while True:
        try:
            line = stdin_q.get(timeout=0.2)
        except queue.Empty:
            continue
        if line is None:
            break
        cmd = json.loads(line)
        try:
            with lock:
                out = _do(cmd, rt, bid, eng, v2)
        except WriteRefused as e:
            out = {"refused": e.code.value, "reason": e.reason, "detail": e.detail}
        except Exception as e:  # noqa: BLE001  reported, the gate judges it
            out = {"error": f"{type(e).__name__}: {e}"}
        print(json.dumps(out, default=str), flush=True)
    term()
    return 0


def _do(cmd: dict[str, Any], rt: Runtime, bid: str, eng: Any, v2: Any) -> dict[str, Any]:
    c = cmd["cmd"]
    if c == "start":
        spec = effect_from_json(cmd["spec"])
        return {"op": eng.start(spec, cmd["lights"], "ace", seed=cmd.get("seed"))}
    if c == "stop":
        restore = eng.stop(cmd["op"], "ace")
        return {"restore": restore, "stages": eng.stop_stages.get(cmd["op"])}
    if c == "op":
        return {"op": v2.store.op(cmd["op"])}
    if c == "frames":
        return {"frames": sum(r["frames_sent"] for r in eng.running())}
    if c == "status":
        return {"running": eng.running(), "open": v2.store.open_ops(), "alerts": list(rt.alerts),
                "e9": e9_host(eng), "health_effects_open": rt.health()["effects_open"]}
    if c == "fault":
        FAULT.update({k: v for k, v in cmd.items() if k in FAULT})
        return {"fault": dict(FAULT)}
    if c == "set_light":
        rc = rt.control().set_light(bid, cmd["light"], **cmd["state"])
        return {"receipt": rc.receipt_id}
    if c == "gc":  # delete every inactive configuration THIS product created (receipt + tag), through its writer
        from hue_bridge_ui.core.address import Address
        from hue_bridge_ui.core.receipts import OpKind
        from hue_bridge_ui.writer.v2 import CFG
        from hue_bridge_ui.writer.writer import Op, Plan
        gone = []
        for row in v2.store.created_rows():
            cid = row[2]
            live = next((x for x in eng._configs() if x["id"] == cid), None)
            if live is None or live.get("status") == "active":
                continue
            v2.execute(Plan(bid, "fx:cfg:gc", (Op(OpKind.delete, Address(CFG, cid), expect_tag=eng._tag_of(live)),)),
                       principal="system:stop-all",
                       confirm=f"delete /clip/v2/resource/entertainment_configuration/{cid}")
            gone.append(cid)
        return {"deleted": gone, "left": [r[2] for r in v2.store.created_rows()]}
    if c in ("obligations", "restore_obligation"):  # the in-server seam POST .../obligations/<id>/restore calls
        from hue_bridge_ui.stream.service import Obligations
        obl = Obligations({bid: eng})
        if c == "obligations":
            return {"obligations": obl.obligations()}
        return obl.restore(cmd["id"], "ace")
    if c == "revert":
        return {"receipt": rt.control().revert(bid, cmd["receipt"]).receipt_id}
    raise ValueError(f"unknown command {c}")


if __name__ == "__main__":
    raise SystemExit(main())
