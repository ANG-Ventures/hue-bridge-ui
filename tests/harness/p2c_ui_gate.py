#!/usr/bin/env python3
"""UI UI exit gate: a real browser drives Hue Bridge UI's controls on the dev
bridge, every write goes app -> DirectControl -> BridgeWriter -> RECORDING PROXY -> bridge, and the
tiles must re-light from the bridge's own SSE event (via /api/events), never from the click.

    python tests/harness/p2c_ui_gate.py --bridge <middle-id> --out <dir>

Env (same as the writer e2e rig): HUE_BRIDGE_UI_BRIDGES (all four, read), HUE_BRIDGE_UI_KEYFILE_<id>,
HUE_BRIDGE_UI_TOKEN_SALT_FILE, and HUE_BRIDGE_UI_WRITABLE_BRIDGES + HUE_BRIDGE_UI_TEST_DESTRUCTIVE_BRIDGES naming ONLY
the dev bridge (fail closed). Live footprint: light 8 / group 82 state (group 82 must be exactly
["8"], `group_scope_error`), one recall of an existing group-82 scene, and two Hue Bridge UI scenes created
then deleted by revert. On ANY exit the rig's `restore_on_exit` force-reverts this run's receipts and
puts light 8 back.

The app runs in-process behind a TLS listener on 127.0.0.1 with a shim that adds the shared
secret + principal (Caddy's job); Chrome maps ui.example:443 to it, so Host/Origin/CSRF are the real
production checks. Prints one summary line:

    0 unexplained; receipts 7; reverted 7; bridge diff 0; relit_from_sse 4/4; refusals 3/3 sent 0; tier=live
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import json
import os
import secrets
import sys
import threading
import time
from collections.abc import Iterator
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO))
from tests.harness import rig_target  # noqa: E402

if _lib := rig_target.setting("browser_lib", "HUE_BRIDGE_UI_BROWSER_LIB"):  # the directory holding headless_chrome
    sys.path.insert(0, str(Path(_lib).expanduser()))

import uvicorn  # noqa: E402

from hue_bridge_ui.config import load  # noqa: E402
from hue_bridge_ui.core.address import Class  # noqa: E402
from hue_bridge_ui.core.tag import tag_of  # noqa: E402
from hue_bridge_ui.runtime import Runtime, build_app  # noqa: E402
from hue_bridge_ui.web.colour import light_rgb  # noqa: E402
from hue_bridge_ui.writer.allowlist import Allowlist  # noqa: E402
from hue_bridge_ui.writer.writer import BridgeWriter, light_signature  # noqa: E402
from tests.e2e.conftest import restore_on_exit  # noqa: E402
from tests.e2e.rig import group_scope_error  # noqa: E402
from tests.fakebridge import make_pki  # noqa: E402
from tests.harness.recording_proxy import RecordingProxy, make_reader, serve_proxy  # noqa: E402
from tests.harness.foreign_diff import foreign_diff  # noqa: E402

LIGHT, GROUP = "8", "82"
_CLASSES = (Class.lights, Class.groups, Class.scenes, Class.rules, Class.schedules, Class.sensors,
            Class.resourcelinks)


# ------------------------------------------------------------------ app behind a Caddy-like shim
def caddy_shim(app: Any, secret: str, principal: str = "ace") -> Any:
    async def asgi(scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope["type"] == "http":
            drop = {b"x-hue-bridge-ui-secret", b"x-hue-bridge-ui-principal", b"x-principal", b"x-forwarded-user"}
            hs = [(k, v) for k, v in scope["headers"] if k.lower() not in drop]
            hs += [(b"x-hue-bridge-ui-secret", secret.encode()), (b"x-hue-bridge-ui-principal", principal.encode())]
            scope = {**scope, "headers": hs}
        await app(scope, receive, send)
    return asgi


@contextlib.contextmanager
def serve_tls(app: Any, cert: Path, key: Path) -> Iterator[int]:
    import socket
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    server = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, log_level="warning",
                                           ssl_certfile=str(cert), ssl_keyfile=str(key), timeout_graceful_shutdown=1))
    t = threading.Thread(target=server.run, daemon=True)
    t.start()
    for _ in range(300):
        if server.started:
            break
        time.sleep(0.02)
    assert server.started, "app did not start"
    try:
        yield port
    finally:
        server.should_exit = True
        t.join(5)
        if t.is_alive():
            server.force_exit = True
            t.join(5)


# ------------------------------------------------------------------ CDP
class Page:
    def __init__(self, ws_url: str) -> None:
        # Lazy: the coordinator venv on the rig executor imports this module for caddy_shim/serve_tls and has
        # no websocket-client; only the browser-host leg needs it.
        import websocket  # websocket-client; harness-only
        self._timeout = websocket.WebSocketTimeoutException
        self.ws = websocket.create_connection(ws_url, timeout=60, suppress_origin=True)
        self.n = 0
        self.console: list[str] = []
        self.cmd("Runtime.enable")
        self.cmd("Log.enable")
        self.cmd("Page.enable")

    def _event(self, m: dict[str, Any]) -> None:
        meth = m.get("method")
        if meth == "Runtime.exceptionThrown":
            self.console.append("exception: " + json.dumps(m["params"]["exceptionDetails"])[:400])
        elif meth == "Runtime.consoleAPICalled" and m["params"]["type"] in ("error", "assert"):
            self.console.append("console.error: " + json.dumps(m["params"]["args"])[:400])
        elif meth == "Log.entryAdded" and m["params"]["entry"]["level"] == "error":
            e = m["params"]["entry"]
            self.console.append(f"log: {e.get('text')} {e.get('url', '')}"[:400])

    def cmd(self, method: str, deadline: float = 45, **params: Any) -> Any:
        self.n += 1
        mid = self.n
        self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
        end = time.monotonic() + deadline
        while time.monotonic() < end:
            try:
                m = json.loads(self.ws.recv())
            except self._timeout:
                continue
            if m.get("id") == mid:
                if "error" in m:
                    raise RuntimeError(f"{method}: {m['error']}")
                return m.get("result")
            self._event(m)
        raise TimeoutError(method)

    def js(self, expr: str, *, await_: bool = True) -> Any:
        r = self.cmd("Runtime.evaluate", expression=expr, awaitPromise=await_, returnByValue=True)
        if r.get("exceptionDetails"):
            raise RuntimeError(f"js: {json.dumps(r['exceptionDetails'])[:600]}")
        return r["result"].get("value")

    def pump(self, seconds: float) -> None:
        end = time.monotonic() + seconds
        self.ws.settimeout(0.2)
        while time.monotonic() < end:
            try:
                self._event(json.loads(self.ws.recv()))
            except self._timeout:
                pass
        self.ws.settimeout(60)

    def go(self, url: str, width: int = 1440, height: int = 900) -> None:
        self.cmd("Emulation.setDeviceMetricsOverride", width=width, height=height, deviceScaleFactor=1,
                 mobile=width < 600)
        self.cmd("Page.navigate", url=url)
        self.wait("window.__hue_bridge_ui && window.__hue_bridge_ui.ready === true", 20)
        self.pump(0.6)

    def wait(self, cond: str, timeout: float = 15) -> Any:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            try:
                v = self.js(f"(() => {{ try {{ return {cond}; }} catch (e) {{ return null; }} }})()")
            except RuntimeError:
                v = None
            if v:
                return v
            self.pump(0.15)
        raise TimeoutError(cond)

    def shot(self, path: Path, full: bool = True) -> int:
        """Full page: the emulated viewport is grown to the page height first, so a `position:fixed`
        bottom nav lands at the bottom of the image (captureBeyondViewport leaves it mid-page)."""
        vw, vh = self.js("[window.innerWidth, window.innerHeight]")
        if full:
            h = min(int(self.js("Math.ceil(document.documentElement.scrollHeight)")), 6000)
            self.cmd("Emulation.setDeviceMetricsOverride", width=vw, height=max(h, vh), deviceScaleFactor=1,
                     mobile=vw < 600)
        self.js("document.body.offsetHeight; new Promise(r => requestAnimationFrame(() => requestAnimationFrame(r)))")
        self.pump(0.3)
        data = base64.b64decode(self.cmd("Page.captureScreenshot", format="png")["data"])
        if full:
            self.cmd("Emulation.setDeviceMetricsOverride", width=vw, height=vh, deviceScaleFactor=1, mobile=vw < 600)
        path.write_bytes(data)
        return len(data)

    def overflow(self) -> dict[str, int]:
        v = self.js("({sw: document.documentElement.scrollWidth, iw: window.innerWidth})")
        return {"sw": int(v["sw"]), "iw": int(v["iw"])}


# ------------------------------------------------------------------ the run
def snapshot(w: BridgeWriter, *, lightstates: bool) -> dict[tuple[Class, str], Any]:
    from hue_bridge_ui.core.address import Resource
    full = w.reader.full()
    out = {(c, str(i)): Resource(c, str(i), b) for c in _CLASSES for i, b in (full.get(c.value) or {}).items()}
    if lightstates:
        for (c, i), r in list(out.items()):
            if c is Class.scenes and tag_of(r) is not None:
                one = w.reader.get_class(f"scenes/{i}")
                out[(c, i)] = Resource(c, i, {**r.body, "lightstates": one.get("lightstates", {})})
    return out


def main() -> int:
    from headless_chrome import launch  # type: ignore[import-not-found]
    ap = argparse.ArgumentParser()
    ap.add_argument("--bridge", required=True)
    ap.add_argument("--out", type=Path, default=Path("p2c-out"))
    args = ap.parse_args()
    bid = args.bridge.upper()
    out: Path = args.out
    (out / "shots").mkdir(parents=True, exist_ok=True)
    allow = Allowlist.from_env()
    allow.check_test_destructive(bid)
    allow.check_writable(bid)
    if allow.writable != frozenset({bid}):
        print(f"HUE_BRIDGE_UI_WRITABLE_BRIDGES must name only {bid}", file=sys.stderr)
        return 2
    tmp = Path(os.environ.get("TMPDIR", "/tmp")) / f"p2c-gate-{os.getpid()}"
    tmp.mkdir(parents=True)
    secret = secrets.token_urlsafe(32)
    (tmp / "secret").write_text(secret)
    env = {**os.environ, "HUE_BRIDGE_UI_SECRET_FILE": str(tmp / "secret"), "HUE_BRIDGE_UI_DB": str(tmp / "state.db"),
           "HUE_BRIDGE_UI_SOCKET": str(tmp / "unused.sock"), "HUE_BRIDGE_UI_JOURNAL_DIR": str(tmp / "journal"),
           "HUE_BRIDGE_UI_POLL_S": "10"}
    settings = load(env)
    rt = Runtime(settings)
    rt.start_live(threads=True)
    spec = next(b for b in settings.bridges if b.bridge_id == bid)
    ip = spec.ip.split(":")[0]
    web = Path(env[f"HUE_BRIDGE_UI_KEYFILE_{bid}"])
    salt = settings.salt()
    proxy_pki = make_pki(tmp / "proxy-pki", bid)
    app_pki = make_pki(tmp / "app-pki", "Hue Bridge UI")
    px = RecordingProxy(bid, ip, 443, settings.ca_path or Path(REPO / "hue_bridge_ui/bridge/ca/hue_bridge_ca.pem"),
                        make_reader(ip, bid, web, salt=salt), {web.read_text().strip(): "web"}, tmp / "proxy.jsonl")
    R: dict[str, Any] = {"tier": "live", "bridge": bid, "steps": [], "console": []}
    with serve_proxy(px, proxy_pki.leaf_cert, proxy_pki.leaf_key) as pport:
        w = BridgeWriter.open(ip, bid, web, journal=tmp / "journal" / bid / "journal.jsonl",
                              db=tmp / "journal" / bid / "receipts.db", allowlist=allow, salt=salt,
                              write_via=("127.0.0.1", pport, proxy_pki.ca), alert=rt.alert)
        rt.writers[bid] = w
        pre_light = w.reader.get_class(f"lights/{LIGHT}")["state"]
        try:
            pre = snapshot(w, lightstates=True)
            err = group_scope_error(GROUP, pre[(Class.groups, GROUP)].body.get("lights"), LIGHT)
            if err:
                print(err, file=sys.stderr)
                return 2
            R["closet_pre"] = {"light8": light_signature(pre_light),
                               "group82_action": light_signature(pre[(Class.groups, GROUP)].body["action"])}
            app = caddy_shim(build_app(rt), secret)
            with serve_tls(app, app_pki.leaf_cert, app_pki.leaf_key) as port, \
                    launch([f"--host-resolver-rules=MAP ui.example:443 127.0.0.1:{port}", "--ignore-certificate-errors",
                            "--window-size=1440,900"]) as b:
                p = Page(b.page_ws())
                try:
                    run_ui(p, rt, w, px, out, R)
                    R["console"] = p.console
                finally:
                    rt.events.close()  # end the browser's event stream before the server stops
        finally:
            R["cleanup"] = restore_on_exit(w, pre_light)
            post = snapshot(w, lightstates=True)
            R["closet_post"] = {"light8": light_signature(w.reader.get_class(f"lights/{LIGHT}")["state"]),
                                "group82_action": light_signature(w.reader.get_class(f"groups/{GROUP}")["action"])}
            R["throwaways_left"] = sorted(f"/{c.value}/{i}" for (c, i), r in post.items()
                                          if (c, i) not in pre and tag_of(r) is not None)
            adv = foreign_diff(pre, post, w.ctx({}))
            # advisory (house activity: foreign timers count down, CLIP sensors tick). The gate part:
            # no finding may sit on a resource a Hue Bridge UI write went to.
            R["foreign_diff"] = [str(f) for f in adv]
            touched = {"/" + "/".join(ln.addr.strip("/").split("/")[:2]) for ln in px.lines}
            R["foreign_diff_on_touched"] = [str(f) for f in adv if f.addr in touched]
            R["proxy_lines"] = [ln.as_json() for ln in px.lines]
            R["unexplained"] = [ln.as_json() for ln in px.unexplained()]
            rt.events.close()
            w.close()
    return report(R, out)


def run_ui(p: Page, rt: Runtime, w: BridgeWriter, px: RecordingProxy, out: Path, R: dict[str, Any]) -> None:
    base = "https://ui.example"
    key = f"{w.bridge_id}/{LIGHT}"
    shots = out / "shots"

    def step(name: str, **kw: Any) -> None:
        R["steps"].append({"step": name, "t": round(time.time(), 3), **kw})
        print(f"  {name}: {json.dumps(kw)[:300]}", flush=True)

    def relit(sel: str, before: int) -> dict[str, Any]:
        """Wait for the tile at `sel` to leave `pending` because of an SSE frame (data-relit)."""
        p.wait(f"!document.querySelector('{sel}').classList.contains('pending') && "
               f"document.querySelector('{sel}').dataset.relit", 15)
        return {"relit_ev": p.js(f"document.querySelector('{sel}').dataset.relit"),
                "frames": rt.events.published - before, "L": p.js(f"window.__hue_bridge_ui.L.get('{key}')")}

    def proxy_n() -> int:
        return len(px.lines)

    # --- room: toggle, drag brightness
    p.go(f"{base}/room/middle/{GROUP}")
    hero = ".hero"
    lit0 = p.js(f"window.__hue_bridge_ui.L.get('{key}').on")
    p.shot(shots / "1440-room_middle_82-before.png", full=False)
    n0, f0 = proxy_n(), rt.events.published
    p.js(f"document.querySelector('{hero} .orb').click()", await_=False)
    r = relit(hero, f0)
    step("toggle_room", was_on=lit0, now=r["L"], proxy_writes=proxy_n() - n0, sse_frames=r["frames"], relit_ev=r["relit_ev"])
    if not r["L"]["on"]:  # we toggled it OFF (it was on): turn it on again for the colour proof
        f0 = rt.events.published
        p.js(f"document.querySelector('{hero} .orb').click()", await_=False)
        r = relit(hero, f0)
        step("toggle_room_on", now=r["L"], sse_frames=r["frames"], relit_ev=r["relit_ev"])
    f0 = rt.events.published
    p.js(f"(() => {{ const i = document.querySelector('{hero} .lum input'); i.value = 35; "
         "i.dispatchEvent(new Event('input', {bubbles: true})); i.dispatchEvent(new Event('change', {bubbles: true})); })()")
    r = relit(hero, f0)
    step("drag_brightness", to_pct=35, now=r["L"], sse_frames=r["frames"], relit_ev=r["relit_ev"])

    # --- Closet light colour from its device page: before / after + bridge readback
    p.go(f"{base}/devices/middle/light/{LIGHT}")
    before_rb = w.reader.get_class(f"lights/{LIGHT}")["state"]
    (out / "closet-before.json").write_text(json.dumps({"bridge_readback": before_rb,
                                                         "ui_state": p.js(f"window.__hue_bridge_ui.L.get('{key}')")}, indent=1))
    p.shot(shots / "closet-colour-1-before.png", full=False)
    f0 = rt.events.published
    p.js(f"(() => {{ const i = document.querySelector('.hero input[data-act=hue]'); i.value = 215; "
         "i.dispatchEvent(new Event('change', {bubbles: true})); })()")
    p.shot(shots / "closet-colour-2-pending.png", full=False)
    r = relit(".hero", f0)
    after_rb = w.reader.get_class(f"lights/{LIGHT}")["state"]
    p.shot(shots / "closet-colour-3-relit-from-sse.png", full=False)
    (out / "closet-after.json").write_text(json.dumps({"bridge_readback": after_rb, "ui_state": r["L"],
                                                        "relit_from_event_id": r["relit_ev"],
                                                        "sse_frames_since_click": r["frames"]}, indent=1))
    want = list(light_rgb(after_rb))
    step("closet_colour", before_xy=before_rb.get("xy"), after_xy=after_rb.get("xy"), colormode=after_rb.get("colormode"),
         ui_rgb=r["L"]["rgb"], readback_rgb=want, ui_matches_bridge=r["L"]["rgb"] == want,
         ui_hero_glow=p.js("getComputedStyle(document.querySelector('.hero')).getPropertyValue('--g')"),
         relit_ev=r["relit_ev"], sse_frames=r["frames"])

    # --- recall an existing group-82 scene (foreign: recall is a state write, permitted)
    p.go(f"{base}/room/middle/{GROUP}")
    sid = p.js("(() => { const b = [...document.querySelectorAll('.scard .recall')].find(x => /Relax/.test(x.getAttribute('aria-label'))) "
               "|| document.querySelector('.scard .recall'); b.click(); return b.dataset.s; })()")
    p.wait("window.__hue_bridge_ui.receipts.length > 0 && /Recall/.test(window.__hue_bridge_ui.receipts.at(-1).label)", 15)
    p.pump(1.5)
    step("recall_scene", scene=sid, receipt=p.js("window.__hue_bridge_ui.receipts.at(-1)"))

    # --- create a palette scene
    p.go(f"{base}/scenes/new?room=middle/{GROUP}&mode=palette")
    p.shot(shots / "1440-scenes_new_palette-live.png")
    p.js("document.querySelector('#sceneform [name=name]').value = 'Hue Bridge UI p2c palette'")
    n_before = p.js("window.__hue_bridge_ui.receipts.length")
    p.js("document.querySelector('#sceneform [data-act=save]').click()", await_=False)
    p.wait(f"window.__hue_bridge_ui.receipts.length > {n_before}", 15)
    created = p.js("window.__hue_bridge_ui.receipts.at(-1)")
    new_sid = created["ops"][0].split()[0].split("/")[2]
    step("create_palette_scene", receipt=created)
    p.wait(f"location.pathname.endsWith('/{new_sid}/edit')", 15)
    p.wait("window.__hue_bridge_ui && window.__hue_bridge_ui.ready", 15)
    p.pump(0.5)
    p.shot(shots / "1440-scene_edit_ours-live.png")
    # --- edit it
    n_before = p.js("window.__hue_bridge_ui.receipts.length")
    p.js("(() => { document.querySelector('#sceneform [name=name]').value = 'Hue Bridge UI p2c edited'; "
         "const r = document.querySelector('#sceneform [data-e=bri]'); r.value = 60; r.dispatchEvent(new Event('input', {bubbles: true})); "
         "document.querySelector('#sceneform [data-act=save]').click(); })()", await_=False)
    p.wait(f"window.__hue_bridge_ui.receipts.length > {n_before}", 15)
    step("edit_scene", receipt=p.js("window.__hue_bridge_ui.receipts.at(-1)"),
         readback_name=w.reader.get_class(f"scenes/{new_sid}")["name"])
    # --- duplicate it
    n_before = p.js("window.__hue_bridge_ui.receipts.length")
    p.js("document.querySelector('#sceneform [data-act=dup]').click()", await_=False)
    p.wait(f"window.__hue_bridge_ui.receipts.length > {n_before}", 15)
    dup = p.js("window.__hue_bridge_ui.receipts.at(-1)")
    step("duplicate_scene", receipt=dup)
    p.wait(f"!location.pathname.endsWith('/{new_sid}/edit')", 15)
    p.wait("window.__hue_bridge_ui && window.__hue_bridge_ui.ready", 15)

    # --- refusal state on a non-writable bridge: three controls, nothing reaches the proxy
    house_front = next(b for b in rt.bridge_ids() if b != w.bridge_id)
    gid = next(g for g, body in rt.items(house_front, "groups") if body.get("type") == "Room" and body.get("lights"))
    p.go(f"{base}/room/{house_front}/{gid}")
    n0 = proxy_n()
    ref: list[str] = []
    p.js("document.querySelector('.hero .orb').click()", await_=False)
    p.pump(0.4)
    ref.append(p.js("document.querySelector('.hero .wnote').textContent"))
    p.js("(() => { const i = document.querySelector('.hero .lum input'); i.value = 20; i.dispatchEvent(new Event('change', {bubbles: true})); })()")
    p.pump(0.4)
    ref.append(p.js("document.querySelector('.hero .wnote').textContent"))
    p.shot(shots / "1440-refusal-room.png", full=False)
    chip = p.js("(() => { const b = document.querySelector('.scard .recall'); if (!b) return false; b.click(); return true; })()")
    p.pump(0.4)
    if chip:
        ref.append(p.js("document.querySelector('#toast .msg').textContent"))
    p.shot(shots / "1440-refusal-recall.png", full=False)
    p.go(f"{base}/room/{house_front}/{gid}", 390, 844)
    p.js("document.querySelector('.hero .orb').click()", await_=False)
    p.pump(0.4)
    p.shot(shots / "390-refusal-room.png", full=False)
    R["refusals"] = {"texts": ref, "sent": proxy_n() - n0, "bridge": house_front, "group": gid}
    step("refusals", **R["refusals"])

    # --- revert everything, newest first, through the app (browser fetch + CSRF)
    recs = p.js("window.__hue_bridge_ui.receipts.filter(r => r.bridge === '%s')" % w.bridge_id)
    reverted = []
    for rec in reversed(recs):
        res = p.js(f"window.__hue_bridge_ui.revert('{rec['bridge']}', '{rec['id']}').then(j => j.receipt.receipt_id, e => 'ERR ' + e.message)")
        reverted.append({"receipt": rec["id"], "label": rec["label"], "revert": res})
    R["receipts"] = recs
    R["reverted"] = reverted
    step("revert_all", n=len(reverted), errors=[x for x in reverted if str(x["revert"]).startswith("ERR")])
    p.pump(2.0)

    # --- 390 / 1440 renders of each touched route: overflow + console
    routes = ["/", f"/room/middle/{GROUP}", f"/devices/middle/light/{LIGHT}", "/scenes",
              f"/scenes/new?room=middle/{GROUP}&mode=current", f"/scenes/new?room=middle/{GROUP}&mode=palette",
              f"/scenes/new?room=middle/{GROUP}&mode=gradient", f"/room/{house_front}/{gid}"]
    foreign_scene = next((s for s, body in rt.items(w.bridge_id, "scenes") if body.get("group") == GROUP), None)
    if foreign_scene:
        routes.append(f"/scenes/middle/{foreign_scene}/edit")
    renders = []
    for wdt, hgt in ((390, 844), (1440, 900)):
        for rte in routes:
            p.go(base + rte, wdt, hgt)
            ov = p.overflow()
            name = f"{wdt}-" + (rte.strip("/").replace("/", "_").replace("?", "_").replace("&", "_").replace("=", "-") or "home")
            size = p.shot(shots / f"{name}.png")
            renders.append({"w": wdt, "route": rte, **ov, "ok": ov["sw"] <= ov["iw"], "png": f"shots/{name}.png", "bytes": size})
    R["renders"] = renders


def report(R: dict[str, Any], out: Path) -> int:
    steps = {s["step"]: s for s in R["steps"]}
    relit = [s for s in ("toggle_room", "toggle_room_on", "drag_brightness", "closet_colour") if s in steps]
    relit_ok = [s for s in relit if steps[s].get("relit_ev") and steps[s].get("sse_frames", 0) >= 1
                and steps[s].get("ui_matches_bridge", True)]
    ref = R.get("refusals", {})
    ro_ok = sum(1 for t in ref.get("texts", []) if t and "is set to read-only for this bridge" in t)
    reverted = R.get("reverted", [])
    rv_ok = [x for x in reverted if not str(x["revert"]).startswith("ERR")]
    diff0 = (R.get("closet_pre") == R.get("closet_post") and not R.get("throwaways_left")
             and not R.get("foreign_diff_on_touched"))
    overflow = [r for r in R.get("renders", []) if not r["ok"]]
    line = (f"{len(R['unexplained'])} unexplained; receipts {len(R.get('receipts', []))}; reverted {len(rv_ok)}/{len(reverted)}; "
            f"bridge diff {'0' if diff0 else 'NONZERO'}; relit_from_sse {len(relit_ok)}/{len(relit)}; "
            f"refusals {ro_ok}/{len(ref.get('texts', []))} sent {ref.get('sent', '?')}; "
            f"overflow {len(overflow)}/{len(R.get('renders', []))}; console_errors {len(R.get('console', []))}; tier={R['tier']}")
    R["summary"] = line
    (out / "gate.json").write_text(json.dumps(R, indent=1, default=str))
    print(line)
    ok = (not R["unexplained"] and len(rv_ok) == len(reverted) > 0 and diff0 and relit and len(relit_ok) == len(relit)
          and ref.get("sent") == 0 and ro_ok == len(ref.get("texts", [])) > 0 and not overflow and not R.get("console"))
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())
