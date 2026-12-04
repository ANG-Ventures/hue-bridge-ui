"""Sequence product process: real writer/backend/service; JSON-line test transport only."""
from __future__ import annotations

import faulthandler
import json
import os
import queue
import signal
import sys
import threading
import time
from pathlib import Path
from typing import Any

from hue_bridge_ui.backend.hue_v1_rules import HueV1RulesBackend
from hue_bridge_ui.bridge.client import DEFAULT_CA, keyfile_from_env
from hue_bridge_ui.config import load
from hue_bridge_ui.control.sequence import SequenceService
from hue_bridge_ui.model.effects import Sequence, effect_from_json
from hue_bridge_ui.stream.service import open_engine
from hue_bridge_ui.writer.allowlist import Allowlist
from hue_bridge_ui.writer.writer import BridgeWriter


def install_diagnostics(writer: Any) -> None:
    """Observe the exact product reads/predicate, without changing their values or decision."""
    from hue_bridge_ui.core.address import Class, canonical
    import hue_bridge_ui.control.sequence as module
    read = writer._read
    safe = getattr(module, "restore_is_safe")

    def traced_read(addr: Any) -> Any:
        body = read(addr)
        fields = {Class.rules: ("lasttriggered", "timestriggered", "actions", "conditions", "status"),
                  Class.sensors: ("state",), Class.lights: ("state", "capabilities")}
        if addr.cls in fields:
            record = {k: body[k] for k in fields[addr.cls] if body is not None and k in body}
            print(json.dumps({"sequence_read": {"at": time.time(),
                  "address": canonical(addr), "body": record}}), file=sys.stderr, flush=True)
        return body

    def traced_safe(readback: Any, last_commanded: Any, closed_at: float, now: float, gamut: Any = None) -> bool:
        result: bool = safe(readback, last_commanded, closed_at, now, gamut)
        print(json.dumps({"sequence_restore_safety": {"readback": readback, "last_commanded": last_commanded,
              "closed_at": closed_at, "now": now, "gamut": gamut, "safe": result}}), file=sys.stderr, flush=True)
        return result

    writer._read = traced_read
    setattr(module, "restore_is_safe", traced_safe)


def main() -> int:
    faulthandler.register(signal.SIGUSR1, all_threads=True)  # a test whose wait times out dumps every stack here
    settings = load()
    bid = settings.bridges[0].bridge_id
    host, _, port = settings.bridges[0].ip.partition(":")
    root = Path(sys.argv[1])
    vh, vp, vca = os.environ["HUE_BRIDGE_UI_FX_WRITE_VIA"].split(":", 2)
    w = BridgeWriter.open(host, bid, keyfile_from_env(bid, settings.env), journal=root / "journal.jsonl",
                          db=root / "receipts.db", allowlist=Allowlist.from_env(settings.env),
                          ca_path=settings.ca_path or DEFAULT_CA, port=int(port or 443),
                          write_via=(vh, int(vp), Path(vca)))
    if os.environ.get("HUE_BRIDGE_UI_SEQUENCE_DIAGNOSTICS") == "1":
        install_diagnostics(w)
    opened = open_engine(w, root, root / "receipts.db", settings.env)
    assert opened is not None
    v2, eng = opened
    svc = SequenceService(HueV1RulesBackend({bid: w}), {bid: eng})
    svc.reconcile()

    def term(*_: Any) -> None:
        # Deliberately host-only shutdown: bridge rules survive the process.
        print(json.dumps({"sequence_shutdown": {"pid": os.getpid(), "at": time.time()}}),
              file=sys.stderr, flush=True)
        eng.stop_all("system:sigterm")
        v2.close()
        w.close()
        os._exit(0)
    signal.signal(signal.SIGTERM, term)
    # The main thread never blocks in a stdin read: a SIGTERM that lands after the interpreter's last signal check
    # but before read() starts is caught by the C handler and its Python handler then waits for the next stdin line,
    # which a test that has just sent SIGTERM never writes. A thread reads stdin; the main thread waits on the queue
    # with a timeout, so a pending handler runs within 0.2 s (the same loop as tests/e2e/fx_product.py).
    stdin_q: queue.Queue[str | None] = queue.Queue()

    def pump() -> None:
        for ln in sys.stdin:
            stdin_q.put(ln)
        stdin_q.put(None)
    threading.Thread(target=pump, name="stdin", daemon=True).start()
    print(json.dumps({"ready": True, "pid": os.getpid()}), flush=True)
    while True:
        try:
            line = stdin_q.get(timeout=0.2)
        except queue.Empty:
            continue
        if line is None:
            break
        try:
            q = json.loads(line)
            cmd = q["cmd"]
            print(json.dumps({"sequence_command": {"phase": "entered", "cmd": cmd,
                  "pid": os.getpid(), "at": time.time()}}), file=sys.stderr, flush=True)
            if cmd == "install":
                spec = effect_from_json(q["spec"])
                assert isinstance(spec, Sequence)
                r = svc.install_sequence(bid, q["name"], spec, "ace")
                out: dict[str, Any] = {"receipt": r.receipt_id, "helper": r.ops[0].addr.id}
            elif cmd == "start":
                out = {"op": svc.start_sequence(bid, q["receipt"], "ace")}
            elif cmd == "stop":
                out = {"op": svc.stop(q["op"], "ace")}
            elif cmd == "uninstall":
                out = {"receipt": svc.uninstall_sequence(bid, q["receipt"], "ace").receipt_id}
            elif cmd == "reconcile":
                out = {"closed": svc.reconcile()}
            elif cmd == "op":
                out = {"op": v2.store.op(q["op"])}
            elif cmd == "status":
                out = {"open": v2.store.open_ops(bid), "sequences": svc.sequences(bid)}
            else:
                raise ValueError(cmd)
        except Exception as e:
            out = {"error": f"{type(e).__name__}: {e}"}
        print(json.dumps({"sequence_command": {"phase": "response", "pid": os.getpid(),
              "at": time.time(), "error": "error" in out}}), file=sys.stderr, flush=True)
        print(json.dumps(out), flush=True)
    term()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
