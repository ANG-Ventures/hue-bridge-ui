"""The engine's v1 subset over HTTPS: exactly what Hue Bridge UI's reader, BridgeWriter,
HueV1RulesBackend and the recording proxy use. Every other path -> 404 with a v1 error envelope.

Error envelopes carry the real address (`/rules`, `/sensors/12/state`), never `/`, so the recording
proxy's `validate_ack` settles them. The access log carries the path with the key segment replaced
by the caller's `key_id`; a username never reaches a log line.
"""

from __future__ import annotations

import json
import logging
import ssl
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

from hue_bridge_ui.engine.core import API_VERSION, CLIP_TYPES, LIMITS, Engine, Principal, V1Error, render
from hue_bridge_ui.engine.keys import may_delete_whitelist

__all__ = ["handle", "serve"]

log = logging.getLogger("hue_bridge_ui.engine.api")
# `: hi` on an idle event stream (v2.eventstream). A write to a client that has gone succeeds once and fails the next
# time, so a dropped client's handler thread and socket are freed within about 2 intervals (+ one 0.2 s poll) with no
# button activity. 5 s keeps that "within seconds" at a cost of 6 bytes per client per 5 s.
STREAM_KEEPALIVE_S = 5.0
_CLASSES = ("lights", "groups", "config", "schedules", "scenes", "rules", "sensors", "resourcelinks")


def _err(t: int, addr: str, desc: str) -> tuple[int, Any]:
    return 200, V1Error(t, addr, desc).envelope()


def _config(e: Engine, viewer: Principal) -> dict[str, Any]:
    lt = e.clock.localtime()
    return {"name": e.cfg.name, "bridgeid": e.bridge_id, "apiversion": API_VERSION, "swversion": API_VERSION,
            "modelid": "hue-bridge-ui-engine", "localtime": lt.strftime("%Y-%m-%dT%H:%M:%S"), "timezone": e.clock.tz,
            "zigbeechannel": e.cfg.zigbeechannel, "whitelist": e.keys.whitelist(viewer), "linkbutton": False}


def _public_config(e: Engine) -> dict[str, Any]:
    """What a bridge answers with no key (`/api/config`, `/api/<unknown>/config`): an app's discovery probe reads
    `bridgeid` here before it asks for the link button. Identity only: no whitelist, no time, no network."""
    bid = e.bridge_id
    out: dict[str, Any] = {"name": e.cfg.name, "bridgeid": bid, "apiversion": API_VERSION, "swversion": API_VERSION,
                           "modelid": "hue-bridge-ui-engine", "factorynew": False, "replacesbridgeid": None}
    if len(bid) == 16 and bid[6:10].upper() == "FFFE":  # EUI-64 from a MAC: the MAC is recoverable, so say it
        out["mac"] = ":".join((bid[:6] + bid[10:])[i:i + 2] for i in range(0, 12, 2)).lower()
    return out


def _capabilities(e: Engine) -> dict[str, Any]:
    out: dict[str, Any] = {}
    for cls in ("lights", "groups", "sensors", "scenes", "schedules", "resourcelinks", "rules"):
        n = len(e.res[cls])
        out[cls] = {"available": LIMITS[cls] - n, "total": LIMITS[cls]}
    nc = sum(len(r.get("conditions") or []) for r in e.res["rules"].values())
    na = sum(len(r.get("actions") or []) for r in e.res["rules"].values())
    out["rules"]["conditions"] = {"available": LIMITS["conditions"] - nc, "total": LIMITS["conditions"]}
    out["rules"]["actions"] = {"available": LIMITS["actions"] - na, "total": LIMITS["actions"]}
    return out


def _class(e: Engine, cls: str, viewer: Principal) -> dict[str, Any]:
    # group 0 (all lights) answers at /groups/0 but is not listed, as on a bridge
    return {rid: render(e, cls, body, viewer) for rid, body in sorted(e.res[cls].items())
            if not (cls == "groups" and rid == "0")}


def _get(e: Engine, viewer: Principal, rest: list[str]) -> tuple[int, Any]:
    if not rest:
        return 200, {c: (_config(e, viewer) if c == "config" else _class(e, c, viewer)) for c in _CLASSES}
    cls = rest[0]
    if cls == "config" and len(rest) == 1:
        return 200, _config(e, viewer)
    if cls == "capabilities" and len(rest) == 1:
        return 200, _capabilities(e)
    if cls == "engine" and rest[1:] == ["health"]:
        return 200, e.health()
    if cls not in _CLASSES or cls == "config":
        return _err(3, "/" + "/".join(rest), f"resource, /{'/'.join(rest)}, not available")
    if len(rest) == 1:
        return 200, _class(e, cls, viewer)
    body = e.res[cls].get(rest[1])
    if body is None:
        return _err(3, "/" + "/".join(rest), f"resource, /{'/'.join(rest)}, not available")
    node: Any = render(e, cls, body, viewer)
    if cls == "scenes" and len(rest) == 2:
        node["lightstates"] = json.loads(json.dumps(e.res["_lightstates"].get(rest[1], {})))
    for seg in rest[2:]:
        node = node.get(seg) if isinstance(node, dict) else None
        if node is None:
            return _err(3, "/" + "/".join(rest), f"resource, /{'/'.join(rest)}, not available")
    return 200, node


def handle(e: Engine, method: str, path: str, body: Any) -> tuple[int, Any, str]:
    """One request -> (status, json body, the path for the access log, username replaced by key_id)."""
    parts = path.split("?", 1)[0].strip("/").split("/")
    if not parts or parts[0] != "api":
        return 404, V1Error(3, "/" + "/".join(parts), "not available").envelope(), path
    if len(parts) == 1:
        if method == "POST":
            with e.lock:
                return (*_link(e, body), path)
        return (*_err(4, "/", "method not available"), path)
    username, rest = parts[1], [p for p in parts[2:] if p]
    viewer = e.keys.authenticate(username)
    # every username anywhere in the path (a whitelist DELETE names another key) -> its key_id; the whitelist
    # target segment is replaced outright, so even an UNKNOWN username there never reaches a log line
    shown = ["<redacted>" if rest[:2] == ["config", "whitelist"] and i == 2 else e.keys.redact(seg)
             for i, seg in enumerate(rest)]
    logged = "/" + "/".join(["api", viewer.key_id if viewer else "<unknown>", *shown])
    if viewer is None:
        if method == "GET" and (rest == ["config"] or (username == "config" and not rest)):
            return 200, _public_config(e), logged
        return (*_err(1, "/" + "/".join(rest), "unauthorized user"), logged)
    with e.lock:
        if method == "GET":
            return (*_get(e, viewer, rest), logged)
        return (*_write(e, viewer, method, rest, body), logged)


def _link(e: Engine, body: Any) -> tuple[int, Any]:
    if not e.link_open():
        return _err(101, "", "link button not pressed")
    dt = str((body or {}).get("devicetype") or "") if isinstance(body, dict) else ""
    if not dt:
        return _err(7, "/devicetype", "invalid value, , for parameter, devicetype")
    _, username = e.keys.mint(dt)
    return 200, [{"success": {"username": username}}]


def _write(e: Engine, viewer: Principal, method: str, rest: list[str], body: Any) -> tuple[int, Any]:
    p = "/" + "/".join(rest)
    if rest[:2] == ["config", "whitelist"] and len(rest) == 3 and method == "DELETE":
        if not may_delete_whitelist(viewer.devicetype):
            return _err(1, p, "unauthorized user")
        kid = e.keys.by_username(rest[2])
        if kid is None or not e.keys.revoke(kid):
            return _err(3, p, f"resource, {p}, not available")
        return 200, [{"success": f"{p} deleted"}]
    if not rest or rest[0] not in ("lights", "groups", "sensors", "rules", "scenes", "schedules", "resourcelinks",
                                   "config"):
        return _err(3, p, f"resource, {p}, not available")
    if method == "POST" and rest[0] == "sensors" and len(rest) == 1 and isinstance(body, dict) and \
            body.get("type") not in CLIP_TYPES:
        return _err(7, f"{p}/type", "invalid value, type, for parameter, type")
    try:
        e.last_created = None
        e.apply_v1_write(viewer, method, p, body)
    except V1Error as x:
        return 200, x.envelope()
    if method == "POST":
        return 200, [{"success": {"id": e.last_created}}]
    if method == "DELETE":
        return 200, [{"success": f"{p} deleted"}]
    dropped = set(e.last_unsupported)  # a plug's non-`on` fields: not applied, so not acknowledged
    return 200, [{"error": {"type": 6, "address": f"{p}/{k}", "description": f"parameter, {k}, not available"}}
                 if k in dropped else {"success": {f"{p}/{k}": v}} for k, v in (body or {}).items()]


def _handler(e: Engine) -> type[BaseHTTPRequestHandler]:
    class H(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, *a: object) -> None:
            return None

        def _send(self, code: int, out: Any) -> None:
            data = json.dumps(out).encode()
            self.send_response(code)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(data)))
            self.end_headers()
            self.wfile.write(data)

        def _body(self) -> Any:
            n = int(self.headers.get("Content-Length") or 0)
            raw = self.rfile.read(n) if n else b""
            try:
                return json.loads(raw) if raw else None
            except ValueError:
                return ValueError

        def _stream(self) -> None:
            """`GET /eventstream/clip/v2` (official-app adapter, hue_bridge_ui.engine.v2): SSE until the client goes away."""
            from hue_bridge_ui.engine.v2 import eventstream
            key = self.headers.get("hue-application-key")
            viewer = e.keys.authenticate(key or "")
            if viewer is None:
                self._send(403, {"errors": [{"description": "unauthorized user"}], "data": []})
                return
            self.close_connection = True
            self.send_response(200)
            for h, v in (("Content-Type", "text/event-stream"), ("Cache-Control", "no-cache"), ("Connection", "close")):
                self.send_header(h, v)
            self.end_headers()
            log.info("GET /eventstream/clip/v2 key=%s -> 200", viewer.key_id)
            try:
                for chunk in eventstream(e, key, lambda: True, keepalive_s=STREAM_KEEPALIVE_S):
                    self.wfile.write(chunk)
                    self.wfile.flush()
            except OSError:
                return

        def _do(self) -> None:
            route = self.path.split("?", 1)[0]
            if route.rstrip("/") == "/eventstream/clip/v2" and self.command == "GET":
                self._stream()
                return
            body = self._body() if self.command != "GET" else None
            if route.startswith("/clip/v2"):  # the official app's v2 surface (hue_bridge_ui.engine.v2)
                from hue_bridge_ui.engine.v2 import handle_v2
                if body is ValueError:
                    self._send(400, {"errors": [{"description": "body contains invalid json"}], "data": []})
                    return
                code, out, logged = handle_v2(e, self.command, self.path, self.headers.get("hue-application-key"), body)
                log.info("%s %s -> %s", self.command, logged, code)
                self._send(code, out)
                return
            if body is ValueError:
                self._send(200, V1Error(2, "/", "body contains invalid json").envelope())
                return
            code, out, logged = handle(e, self.command, self.path, body)
            log.info("%s %s -> %s", self.command, logged, code)
            self._send(code, out)

        do_GET = do_PUT = do_POST = do_DELETE = _do

    return H


@contextmanager
def serve(e: Engine, cert: Path, key: Path, host: str = "127.0.0.1", port: int = 0) -> Iterator[int]:
    srv = ThreadingHTTPServer((host, port), _handler(e))
    srv.daemon_threads = True
    ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    ctx.load_cert_chain(str(cert), str(key))
    srv.socket = ctx.wrap_socket(srv.socket, server_side=True)
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        yield int(srv.server_address[1])
    finally:
        srv.shutdown()
        srv.server_close()
