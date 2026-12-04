#!/usr/bin/env python3
"""Browser-host leg of effects-ui. No browser on the rig executor.

    HUE_BRIDGE_UI_BROWSER_LIB=<dir> .venv/bin/python -m tests.harness.effects_ui_driver \
        --run <coordinator uuid> --out <dir>

Waits for the coordinator gate's rig-state/ui-product/ui-ready.json (same run), then opens
`ssh -N -L 127.0.0.1:<local>:127.0.0.1:<port> $HUE_BRIDGE_UI_RIG_HOST` for this process's lifetime only (pid
printed, terminated in `finally`). The browser host's headless Chrome maps ui.example:443 to that local port, so
Host/Origin/CSRF are the production checks. The /__ui/observe callbacks ride the same tunnel to the
gate, which reads the bridge oracle itself. Security/lifetime: the gate's TLS listener and this
tunnel are loopback on both hosts, exist only while the gate runs, and nothing binds a LAN interface.
"""
from __future__ import annotations

import argparse
import json
import socket
import subprocess
import time
from pathlib import Path

import httpx

from tests.harness.effects_ui_actions import drive
from tests.harness.coordinator import RIG_HOST, ROOT
from tests.harness.p2c_ui_gate import Page

READY = f"{ROOT}/rig-state/ui-product/ui-ready.json"


def remote_port(run: str, timeout: float) -> int:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        r = subprocess.run(["ssh", "-o", "BatchMode=yes", RIG_HOST, f"cat {READY}"], capture_output=True)
        if r.returncode == 0:
            data = json.loads(r.stdout)
            if data.get("run") == run:
                return int(data["port"])
        time.sleep(2)
    raise SystemExit("coordinator gate never published ui-ready.json for this run")


def main() -> None:
    from headless_chrome import launch  # type: ignore[import-not-found]
    ap = argparse.ArgumentParser()
    ap.add_argument("--run", required=True)
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--wait", type=float, default=600)
    ap.add_argument("--preflight", action="store_true")
    args = ap.parse_args()
    port = remote_port(args.run, args.wait)
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        local = int(s.getsockname()[1])
    tunnel = subprocess.Popen(["ssh", "-N", "-o", "BatchMode=yes", "-o", "ExitOnForwardFailure=yes",
                               "-L", f"127.0.0.1:{local}:127.0.0.1:{port}", RIG_HOST])
    print(f"tunnel pid {tunnel.pid}: 127.0.0.1:{local} -> {RIG_HOST} 127.0.0.1:{port}", flush=True)
    try:
        with httpx.Client(verify=False, base_url=f"https://127.0.0.1:{local}", timeout=60) as client:
            for _ in range(150):
                try:
                    client.get("/health")
                    break
                except httpx.HTTPError:
                    assert tunnel.poll() is None, "ssh tunnel exited"
                    time.sleep(0.2)

            # /health does not exercise the effects projection's bridge reads. Prove the
            # actual route over the same tunnel before Chrome or any UI write is attempted.
            started = time.monotonic()
            response = client.get("/effects?tab=run&room=middle/82")
            response.raise_for_status()
            assert 'id="fxrun"' in response.text, "effects preflight returned the wrong page"
            print(f"effects GET preflight PASS in {time.monotonic() - started:.3f}s", flush=True)

            def observe(stage: str) -> None:
                client.post("/__ui/observe", json={"stage": stage}).raise_for_status()
            with launch([f"--host-resolver-rules=MAP ui.example:443 127.0.0.1:{local}",
                         "--ignore-certificate-errors", "--window-size=1440,900"]) as browser:
                page = Page(browser.page_ws())
                try:
                    if args.preflight:
                        page.go("https://ui.example/effects?tab=run&room=middle/82")
                        assert page.js("!!document.getElementById('fxrun')")
                        observe("preflight")
                        print("effects browser navigation preflight PASS", flush=True)
                        return
                    result = drive(page, args.out, lambda: observe("running"), lambda: observe("restored"))
                    client.post("/__ui/observe", json={"stage": "done", "result": result}).raise_for_status()
                finally:
                    page.ws.close()
    finally:
        tunnel.terminate()
        tunnel.wait(10)
    print("browser-host effects UI leg PASS")


if __name__ == "__main__":
    main()
