#!/usr/bin/env python3
"""Front-door relight gate: the REAL https://<FRONT_HOST> (Caddy -> container
`hue-bridge-ui-hue-bridge-ui-1`, writes on Middle), not the app in-process.

    python tests/harness/frontdoor_relight_gate.py --runs 20 --hold 45 --out <dir>

`--hold N` first opens N extra `/api/events` streams through Caddy (other tabs), the condition that
starved the deployed app: with the old sync stream each held one of anyio's 40 threadpool tokens, so a fresh page
got `open` and then 0 frames. A run counts only if all N held streams said `: hello` and are still
open both when it starts and when it ends (a gate with 0 live held streams does not test the bug).
Then `--runs` times: a FRESH page load of Middle light 8's device page, one toggle through the UI,
and the tile must re-light from the SSE event (`.hero` leaves `pending` with `dataset.relit` set,
i.e. `onFrames` ran on a bridge frame) with the elapsed time, measured AFTER the check, <= `--within`.
Each run is then put back: a second UI toggle (also timed, not counted), and the bridge itself (read
DIRECTLY from the bridge, never through Hue Bridge UI) must equal the start state.

Restoration never depends on the browser: whenever the bridge differs from the start state (after a
run, and ALWAYS in the outer `finally`, including after a CDP/page failure), light 8 is written back
through Hue Bridge UI's own write API from Python (Origin + CSRF over verified HTTPS) and re-read from the
bridge. TLS is verified everywhere: the bridge against the packaged Hue roots (CN == bridge id, the
bridge has no SAN so check_hostname is off), Hue Bridge UI against the Sam local root CA.

Read-only creds: the Middle bridge key via `op-cached-read` (GET only on the bridge; every write goes
through Hue Bridge UI). Prints one line and exits 0 only on runs/runs relit, held N/N, light 8 restored
exactly and no exception:

    relit 20/20 within 3.0s (p50 0.31s max 0.62s); held 45/45; light 8 restored exactly; tier=frontdoor
"""

from __future__ import annotations

import argparse
import http.client
import json
import os
import selectors
import socket
import ssl
import subprocess
import sys
import threading
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
if str(REPO) not in sys.path:  # run as `python tests/harness/frontdoor_relight_gate.py`
    sys.path.insert(0, str(REPO))

from tests.harness import rig_target  # noqa: E402

_TARGET = rig_target.load()  # the live Middle: private rig configuration, never a literal in the tree
MIDDLE, BRIDGE_IP, LIGHT = _TARGET.bridge, _TARGET.host, "8"
# the bridge app key (read-only use): a secret-store reference and the command that reads it, private rig settings
KEY_REF = rig_target.setting("bridge_key_ref", "HUE_BRIDGE_UI_RIG_KEY_REF")
KEY_READER = rig_target.setting("secret_reader", "HUE_BRIDGE_UI_SECRET_READER")
# the front door's address: a documentation-range default; a live run sets HUE_BRIDGE_UI_FRONT_ADDR
# the production front door's address and the host name its certificate and the app's allowlist carry (a private
# rig setting: env first, then the rig-target file; the default is the documentation name)
FRONT = os.environ.get("HUE_BRIDGE_UI_FRONT_ADDR", "192.0.2.18")
FRONT_HOST = rig_target.setting("front_host", "HUE_BRIDGE_UI_FRONT_HOST") or "ui.example"
BRIDGE_CA = REPO / "hue_bridge_ui/bridge/ca/hue_bridge_ca.pem"
FRONT_CA = Path(rig_target.setting("front_ca", "HUE_BRIDGE_UI_FRONT_CA") or "front-ca-not-configured.crt").expanduser()
FIELDS = ("on", "bri", "colormode", "xy", "ct")


def bridge_ctx() -> ssl.SSLContext:
    """Pinned Hue roots, CERT_REQUIRED; the leaf CN (bridge id) is checked in `bridge_light`."""
    ctx = ssl.create_default_context(cafile=str(BRIDGE_CA))
    ctx.check_hostname = False  # the bridge leaf carries its id in CN, no SAN for the IP
    ctx.verify_mode = ssl.CERT_REQUIRED
    return ctx


def front_ctx() -> ssl.SSLContext:
    """Hue Bridge UI through Caddy: Sam local root CA, hostname `Hue Bridge UI` checked. Python >= 3.13 adds
    VERIFY_X509_STRICT, which rejects Caddy's Sam-CA leaf (no Authority Key Identifier); chain and
    hostname are still verified with it off."""
    ctx = ssl.create_default_context(cafile=str(FRONT_CA))
    ctx.verify_flags &= ~ssl.VERIFY_X509_STRICT
    return ctx


def key() -> str:
    if not (KEY_READER and KEY_REF):
        raise SystemExit("no bridge key reader configured (HUE_BRIDGE_UI_SECRET_READER + HUE_BRIDGE_UI_RIG_KEY_REF)")
    k = subprocess.run([str(Path(KEY_READER).expanduser()), KEY_REF],
                       capture_output=True, text=True, timeout=60).stdout.strip()
    if not k:
        raise SystemExit("no Middle bridge key from the configured reader")
    return k


def bridge_light(k: str) -> dict[str, Any]:
    conn = http.client.HTTPSConnection(BRIDGE_IP, 443, context=bridge_ctx(), timeout=10)
    try:
        conn.request("GET", f"/api/{k}/lights/{LIGHT}")
        r = conn.getresponse()
        cert = conn.sock.getpeercert() if conn.sock is not None else None
        cn = ""
        for rdn in (cert or {}).get("subject", ()):
            for pair in rdn:
                if pair[0] == "commonName":
                    cn = str(pair[1])
        if str(cn).lower() != MIDDLE.lower():
            raise ssl.SSLError(f"bridge leaf CN {cn!r} is not {MIDDLE}")
        s: dict[str, Any] = json.loads(r.read())["state"]
    finally:
        conn.close()
    return {f: s.get(f) for f in FIELDS}


def same(a: dict[str, Any], b: dict[str, Any]) -> bool:
    if a["on"] != b["on"] or a["bri"] != b["bri"] or a["colormode"] != b["colormode"]:
        return False
    if a["colormode"] == "xy":
        return all(abs(float(x) - float(y)) < 0.0015 for x, y in zip(a["xy"] or [], b["xy"] or [], strict=False))
    return bool(a["colormode"] != "ct" or a["ct"] == b["ct"])


class _Front(http.client.HTTPSConnection):
    """HTTPS to Caddy at FRONT with SNI + hostname check on `Hue Bridge UI` (no DNS dependency)."""

    def __init__(self) -> None:
        super().__init__(FRONT_HOST, 443, context=front_ctx(), timeout=15)

    def connect(self) -> None:
        raw = socket.create_connection((FRONT, 443), self.timeout)
        self.sock = front_ctx().wrap_socket(raw, server_hostname=FRONT_HOST)


def front_write(body: dict[str, Any]) -> int:
    """One write on Middle light 8 through Hue Bridge UI's own API (CSRF + same-origin), browser-free."""
    c = _Front()
    try:
        c.request("GET", "/api/csrf")
        tok = json.loads(c.getresponse().read())["csrf"]
        c.request("POST", f"/api/write/light/{MIDDLE}/{LIGHT}", body=json.dumps(body),
                  headers={"Content-Type": "application/json", "Origin": f"https://{FRONT_HOST}",
                           "X-Hue-Bridge-UI-CSRF": tok})
        r = c.getresponse()
        r.read()
        return r.status
    finally:
        c.close()


def restore(k: str, start: dict[str, Any], tries: int = 3, settle: float = 5.0) -> tuple[bool, dict[str, Any] | None]:
    """Put light 8 back to `start` via Hue Bridge UI, verified by a DIRECT bridge readback. Never raises."""
    now: dict[str, Any] | None = None
    for _ in range(tries):
        try:
            now = bridge_light(k)
            if same(now, start):
                return True, now
            body: dict[str, Any] = {"on": True, "bri": start["bri"]}
            if start["colormode"] == "xy" and start["xy"]:
                body["xy"] = start["xy"]
            elif start["colormode"] == "ct" and start["ct"] is not None:
                body["ct"] = start["ct"]
            print(f"restore: bridge {json.dumps(now)} != start; writing back via Hue Bridge UI",
                  file=sys.stderr, flush=True)
            front_write(body)
            if not start["on"]:
                front_write({"on": False})
            end = time.monotonic() + settle
            while time.monotonic() < end:
                now = bridge_light(k)
                if same(now, start):
                    return True, now
                time.sleep(0.25)
        except Exception as e:  # noqa: BLE001 -- restoration retries every failure, reports the last state
            print(f"restore attempt failed: {type(e).__name__}: {e}", file=sys.stderr, flush=True)
            time.sleep(1)
    return False, now


class Holder:
    """N extra EventSources through Caddy (other open tabs), raw TLS so nothing buffers. A reader
    thread keeps draining them; `live()` counts streams that said `: hello` and are not closed."""

    def __init__(self, n: int) -> None:
        self.n = n
        self.hello: set[int] = set()
        self.dead: set[int] = set()
        self.frames: list[float] = []  # monotonic arrival of light-8 frames on stream 0 (diagnostic)
        self.socks: list[ssl.SSLSocket] = []
        self._sel = selectors.DefaultSelector()
        self._stop = False
        for i in range(n):
            raw = socket.create_connection((FRONT, 443), timeout=10)
            s = front_ctx().wrap_socket(raw, server_hostname=FRONT_HOST)
            s.sendall(f"GET /api/events HTTP/1.1\r\nHost: {FRONT_HOST}\r\nAccept: text/event-stream\r\n\r\n".encode())
            s.setblocking(False)
            self.socks.append(s)
            self._sel.register(s, selectors.EVENT_READ, (i, bytearray()))
        self._t = threading.Thread(target=self._drain, daemon=True)
        self._t.start()

    def _drain(self) -> None:
        while not self._stop:
            for sk, _ in self._sel.select(timeout=0.5):
                i, buf = sk.data
                s = sk.fileobj
                while True:
                    try:
                        d = s.recv(65536)  # type: ignore[union-attr]
                    except (ssl.SSLWantReadError, BlockingIOError):
                        break
                    except OSError:
                        d = b""
                    if not d:
                        self.dead.add(i)
                        self._sel.unregister(s)
                        break
                    if i == 0 and f'"k":"{MIDDLE}/{LIGHT}"'.encode() in d:
                        self.frames.append(time.monotonic())
                    if i not in self.hello:
                        buf += d
                        if b": hello" in buf:
                            self.hello.add(i)
                            buf.clear()

    def live(self) -> int:
        return len(self.hello - self.dead)

    def wait_ready(self, t: float) -> int:
        end = time.monotonic() + t
        while self.live() < self.n and time.monotonic() < end:
            time.sleep(0.1)
        return self.live()

    def close(self) -> None:
        self._stop = True
        for s in self.socks:
            try:
                s.close()
            except OSError:
                pass


class Page:
    def __init__(self, ws_url: str) -> None:
        import websocket  # websocket-client; harness-only
        self._closed = (websocket.WebSocketTimeoutException,)
        self.ws = websocket.create_connection(ws_url, timeout=5, suppress_origin=True)
        self.i = 0

    def cmd(self, method: str, deadline: float = 45, **params: Any) -> dict[str, Any]:
        self.i += 1
        mid = self.i
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        end = time.time() + deadline
        while time.time() < end:
            try:
                m = json.loads(self.ws.recv())
            except self._closed:
                continue
            if m.get("id") == mid:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                res: dict[str, Any] = m.get("result", {})
                return res
        raise TimeoutError(method)

    def js(self, expr: str) -> Any:
        r = self.cmd("Runtime.evaluate", expression=expr, returnByValue=True, awaitPromise=True)
        if r.get("exceptionDetails"):
            raise RuntimeError(str(r["exceptionDetails"])[:300])
        return r.get("result", {}).get("value")

    def wait(self, expr: str, t: float, step: float = 0.05) -> float | None:
        """Seconds until `expr` held, measured AFTER the evaluation that saw it (may exceed `t`)."""
        t0 = time.monotonic()
        while time.monotonic() - t0 < t:
            if self.js(expr):
                return time.monotonic() - t0
            time.sleep(step)
        return None

    def kill(self) -> None:
        self.ws.close()


HERO_DONE = ("(() => { const h = document.querySelector('.hero'); "
             "return !!h && !h.classList.contains('pending') && !!h.dataset.relit; })()")


def toggle(p: Page, within: float) -> tuple[float | None, str]:
    """One UI toggle on a loaded page; seconds until the tile re-lit from the event, or None."""
    p.js("(() => { const h = document.querySelector('.hero'); delete h.dataset.relit; "
         "window.__t0 = performance.now(); document.querySelector('.hero .orb').click(); })()")
    dt = p.wait(HERO_DONE, within)
    note = p.js("document.querySelector('.hero .wnote')?.textContent || ''") or ""
    return dt, note


def launch(args: list[str]) -> Any:
    lib = rig_target.setting("browser_lib", "HUE_BRIDGE_UI_BROWSER_LIB")  # the directory holding headless_chrome
    if lib:
        sys.path.insert(0, str(Path(lib).expanduser()))
    import headless_chrome as hc  # type: ignore[import-not-found]
    return hc.launch(args)


def _kill_cdp_after_run0(i: int, p: Page) -> None:
    if i == 0:
        p.kill()


def main(argv: list[str] | None = None, *, fault: Callable[[int, Page], None] | None = None) -> int:
    """`fault(i, page)` runs right after run i's first toggle (tests inject a CDP failure there)."""
    ap = argparse.ArgumentParser()
    ap.add_argument("--runs", type=int, default=20)
    ap.add_argument("--hold", type=int, default=45, help="extra /api/events streams held open (other tabs)")
    ap.add_argument("--within", type=float, default=3.0)
    ap.add_argument("--out", type=Path, default=None)
    ap.add_argument("--fault-after-first-toggle", action="store_true",
                    help="drill: close the CDP socket after run 0's first toggle (must still restore, exit 1)")
    a = ap.parse_args(argv)
    if a.fault_after_first_toggle and fault is None:
        fault = _kill_cdp_after_run0
    if not _TARGET.configured:
        raise SystemExit("no live rig target configured (HUE_BRIDGE_UI_RIG_BRIDGE_ID/HOST or ~/.config/hue_bridge_ui/rig-target.json)")
    k = key()
    start = bridge_light(k)
    rows: list[dict[str, Any]] = []
    holder: Holder | None = None
    failure: str | None = None
    restored: bool = False
    end: dict[str, Any] | None = None
    args = ["--window-size=1280,900", f"--host-resolver-rules=MAP {FRONT_HOST}:443 {FRONT}:443",
            "--ignore-certificate-errors", "--remote-allow-origins=*"]
    try:
        if a.hold:
            holder = Holder(a.hold)
            holder.wait_ready(15)
        with launch(args) as b:
            p = Page(b.page_ws())
            p.cmd("Page.enable")
            p.cmd("Runtime.enable")
            for i in range(a.runs):
                held0 = holder.live() if holder else 0
                t_run = time.time()
                p.cmd("Page.navigate", url=f"https://{FRONT_HOST}/devices/middle/light/{LIGHT}?gate={i}")
                ready = p.wait("document.readyState === 'complete' && !!(window.__hue_bridge_ui && window.__hue_bridge_ui.ready)", 20)
                if ready is None:
                    rows.append({"run": i, "relit_s": None, "counted": False, "note": "page never ready"})
                    continue
                time.sleep(0.5)  # EventSource open
                t_click = time.monotonic()
                dt, note = toggle(p, a.within)
                seen = [round(f - t_click, 3) for f in (holder.frames if holder else []) if f >= t_click][:3]
                if fault is not None:
                    fault(i, p)
                back, _ = toggle(p, a.within)  # restore through the UI too
                held1 = holder.live() if holder else 0
                counted = dt is not None and dt <= a.within and held0 == a.hold and held1 == a.hold
                rows.append({"run": i, "at": time.strftime("%H:%M:%SZ", time.gmtime(t_run)),
                             "relit_s": None if dt is None else round(dt, 3), "counted": counted,
                             "held": [held0, held1], "note": note, "server_frame_s": seen,
                             "back_s": None if back is None else round(back, 3)})
                print(json.dumps(rows[-1]), flush=True)
                if back is None:
                    time.sleep(1.5)
                if not same(bridge_light(k), start):  # the second toggle did not land: write it back
                    ok, _ = restore(k, start)
                    rows[-1]["restored_by"] = "api" if ok else "FAILED"
    except Exception as e:  # noqa: BLE001 -- recorded, fails the gate; restoration below still runs
        failure = f"{type(e).__name__}: {e}"
        print(f"gate aborted: {failure}", file=sys.stderr, flush=True)
    finally:
        try:
            restored, end = restore(k, start)
        finally:
            if holder:
                holder.close()
    good = sorted(r["relit_s"] for r in rows if r["counted"])
    p50 = good[len(good) // 2] if good else None
    line = (f"relit {len(good)}/{a.runs} within {a.within}s (p50 {p50}s max {good[-1] if good else None}s); "
            f"held {min((min(r['held']) for r in rows if 'held' in r), default=0)}/{a.hold}; light 8 "
            f"{'restored exactly' if restored else 'NOT RESTORED ' + json.dumps(end)}; tier=frontdoor"
            + (f"; ABORTED {failure}" if failure else ""))
    print(line)
    if a.out:
        a.out.mkdir(parents=True, exist_ok=True)
        (a.out / "frontdoor-relight.json").write_text(json.dumps(
            {"start": start, "end": end, "rows": rows, "failure": failure, "summary": line}, indent=1))
    return 0 if len(good) == a.runs and restored and failure is None else 1


if __name__ == "__main__":
    raise SystemExit(main())
