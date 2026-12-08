"""Read-only, per-bridge HTTP client: the credential boundary.

The raw v1 username lives in exactly one place, a name-mangled attribute of
`ReadOnlyBridgeClient`. Before any body leaves this module every whitelist
username (ours or foreign) in `owner` fields, `/api/<user>/` paths and the
`config.whitelist` keys is replaced by `key:<label-or-hmac8>`; any 40-char
key-shaped string that still survives is redacted and reported as a
`tokeniser_miss` alert.

GET only. There is deliberately no method that sends any other verb
(`tests/bridge/test_client.py` asserts it via `dir()`).
"""

from __future__ import annotations

import hashlib
import hmac
import json
import logging
import os
import re
import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from importlib import resources
from pathlib import Path
from typing import Any

import httpx

from hue_bridge_ui.core.address import generation_token
from hue_bridge_ui.core.refs import KEY_SHAPE

__all__ = [
    "DEFAULT_CA",
    "KEEPALIVE_SOCKET_OPTIONS",
    "KEY_SHAPE",
    "OUR_LABEL",
    "AlertHook",
    "BridgeError",
    "KeyRevoked",
    "PinError",
    "ReadOnlyBridgeClient",
    "RedactingFilter",
    "bridge_ssl_context",
    "check_peer",
    "hmac8",
    "keyfile_from_env",
    "token_for",
]

log = logging.getLogger("hue_bridge_ui.bridge.client")

DEFAULT_CA = Path(str(resources.files("hue_bridge_ui.bridge") / "ca" / "hue_bridge_ca.pem"))
OUR_LABEL = "web"
_API_PATH = re.compile(r"/api/([^/\s\"']+)/")
_V2_RID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")

AlertHook = Callable[[str, str, str], None]  # (kind, bridge_id, detail)

# TCP keepalive on the eventstream socket: a dead peer is found in <= idle + intvl * cnt = 20 + 5 * 3 = 35 s and
# surfaces as a read error. TCP_KEEPIDLE is Linux (the python:3.12 image); macOS names it TCP_KEEPALIVE.
KEEPALIVE_IDLE_S, KEEPALIVE_INTVL_S, KEEPALIVE_CNT = 20, 5, 3
_KEEPALIVE_IDLE = getattr(socket, "TCP_KEEPIDLE", None) or getattr(socket, "TCP_KEEPALIVE", None)
assert isinstance(_KEEPALIVE_IDLE, int), "TCP keepalive idle option unavailable"
KEEPALIVE_SOCKET_OPTIONS: list[tuple[int, int, int]] = [
    (socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1),
    (socket.IPPROTO_TCP, _KEEPALIVE_IDLE, KEEPALIVE_IDLE_S),
    (socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, KEEPALIVE_INTVL_S),
    (socket.IPPROTO_TCP, socket.TCP_KEEPCNT, KEEPALIVE_CNT),
]


class BridgeError(RuntimeError):
    """The bridge answered with an error envelope or a non-2xx (message is tokenised)."""

    diagnostic = ""


def read_failure(error: BaseException) -> str:
    """Safe source diagnostics, never arbitrary exception messages, URLs or response bodies."""
    parts: list[str] = []
    seen: set[int] = set()
    while id(error) not in seen:
        seen.add(id(error))
        part = type(error).__name__
        if isinstance(error, BridgeError) and error.diagnostic:
            part += f" ({error.diagnostic})"
        value = getattr(error, "errno", None)
        if type(value) is int:
            part += f" errno={value}"
        parts.append(part)
        cause = error.__cause__ or (None if error.__suppress_context__ else error.__context__)
        if cause is None:
            break
        error = cause
    return " <- ".join(parts)


def _read_error(bridge_id: str, endpoint: str, reason: str) -> BridgeError:
    error = BridgeError(f"{bridge_id}: {endpoint}: {reason}")
    error.diagnostic = f"{endpoint}: {reason}"
    return error


class KeyRevoked(BridgeError):
    """`GET /auth/v1` answered 401/403: the bridge no longer knows this key (revoked). Nothing else raises it."""


class PinError(BridgeError):
    """TLS leaf did not chain to the pinned CA or its CN is not the bridge id."""


def _null_alert(kind: str, bridge_id: str, detail: str) -> None:
    log.error("ALERT %s bridge=%s %s", kind, bridge_id, detail)


def bridge_ssl_context(ca_path: Path = DEFAULT_CA) -> ssl.SSLContext:
    """Verify against the pinned Hue roots only; the hostname checked is the bridge id (SNI)."""
    ctx = ssl.create_default_context(cafile=str(ca_path))
    ctx.check_hostname = True
    ctx.hostname_checks_common_name = True  # bridge leaves carry the id in CN, no SAN
    return ctx


def check_peer(response: httpx.Response, bridge_id: str) -> None:
    """Assert the TLS leaf CN == bridge id (independent of the SNI hostname check)."""
    stream = response.extensions.get("network_stream")
    ssl_obj = stream.get_extra_info("ssl_object") if stream is not None else None
    if ssl_obj is None:
        raise PinError(f"{bridge_id}: no TLS session to check")
    cert = ssl_obj.getpeercert()
    cn = ""
    for rdn in (cert or {}).get("subject", ()):
        for k, v in rdn:
            if k == "commonName":
                cn = str(v)
    if cn.lower() != bridge_id.lower():
        raise PinError(f"{bridge_id}: leaf CN {cn!r} is not the bridge id")


def hmac8(raw: str, salt: bytes) -> str:
    """First 8 hex of HMAC-SHA256(salt, raw key) (sha256 when no salt): the key's generation id."""
    return (hmac.new(salt, raw.encode(), hashlib.sha256) if salt
            else hashlib.sha256(raw.encode())).hexdigest()[:8]


def token_for(raw: str, salt: bytes, labels: Mapping[str, str] | None = None) -> str:
    """`key:<label-or-hmac8>`. `labels` maps hmac8 -> label (configured, never raw keys)."""
    digest = hmac8(raw, salt)
    return "key:" + (labels or {}).get(digest, digest)


_SCHED_ONE = re.compile(r"^/schedules/[0-9]{1,32}$")
_SCHED_FIELD = re.compile(r"^/schedules/[0-9]{1,32}/command$")


def keyfile_from_env(bridge_id: str, env: Mapping[str, str] | None = None) -> Path:
    env = os.environ if env is None else env
    name = f"HUE_BRIDGE_UI_KEYFILE_{bridge_id.upper()}"
    val = env.get(name)
    if not val:
        raise BridgeError(f"env {name} not set")
    return Path(val)


class RedactingFilter(logging.Filter):
    """Rewrites `/api/<anything>/` -> `/api/***/` and any key-shaped run before any sink."""

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        red = KEY_SHAPE.sub("***", _API_PATH.sub("/api/***/", msg))
        if red != msg:
            record.msg, record.args = red, None
        return True


# httpx logs every request URL at INFO; v1 puts the key in the path.
for _name in ("httpx", "httpcore"):
    logging.getLogger(_name).addFilter(RedactingFilter())


class ReadOnlyBridgeClient:
    """GET-only client for one bridge. Construct with `(ip, bridge_id, key_path)`."""

    def __init__(
        self,
        ip: str,
        bridge_id: str,
        key_path: Path | str,
        *,
        ca_path: Path = DEFAULT_CA,
        port: int = 443,
        salt: bytes = b"",
        labels: Mapping[str, str] | None = None,
        alert: AlertHook = _null_alert,
        timeout: float = 10.0,
        connect: bool = True,
    ) -> None:
        """`connect=False`: no request here (the caller reads the whitelist itself; `Runtime.start_live` does, so one
        bridge that cannot be reached at start does not stop the others)."""
        self.ip = ip
        self.bridge_id = bridge_id.upper()
        self.__key = Path(key_path).read_text(encoding="utf-8").strip()
        if not self.__key:
            raise BridgeError(f"{self.bridge_id}: empty key file")
        self._salt = salt
        self._labels = dict(labels or {})
        self._alert = alert
        self._base = f"https://{ip}:{port}"
        self._http = httpx.Client(verify=bridge_ssl_context(ca_path), timeout=timeout)
        # the eventstream gets its own transport: TCP keepalive finds a half-open stream (sse.py), and no pooled
        # reuse, so every stream is one fresh connection the first-line watchdog can shut down
        self._stream_http = httpx.Client(
            timeout=timeout,
            transport=httpx.HTTPTransport(verify=bridge_ssl_context(ca_path), socket_options=KEEPALIVE_SOCKET_OPTIONS,
                                          limits=httpx.Limits(max_keepalive_connections=0)))
        self._usernames: frozenset[str] = frozenset()
        # hmac8 of every username in the last whitelist read (generation presence for
        # `schedule_key_stale` / `schedule_key_missing`); never the keys themselves
        self.whitelist_generations: frozenset[str] = frozenset()
        # stored username -> hmac8 of the raw key: a cloud-minted key is stored by the bridge (whitelist entry,
        # schedule `command.address`) as its `hue-application-id` (measured on a test bridge)
        self._aliases: dict[str, str] = {}
        self.our_token = "key:" + OUR_LABEL
        if connect:
            self.refresh_whitelist()

    def __repr__(self) -> str:
        return f"ReadOnlyBridgeClient(ip={self.ip!r}, bridge_id={self.bridge_id!r})"

    __str__ = __repr__

    def close(self) -> None:
        self._http.close()
        self._stream_http.close()

    # ------------------------------------------------------------------ tokeniser
    def _token(self, raw: str) -> str:
        if raw == self.__key:
            return self.our_token
        if raw in self._aliases:
            h = self._aliases[raw]
            return "key:" + self._labels.get(h, h)
        return token_for(raw, self._salt, self._labels)

    def _hmac8(self, raw: str) -> str:
        return self._aliases.get(raw) or hmac8(raw, self._salt)

    def _tok_str(self, s: str) -> str:
        if s.startswith("key:"):
            return s
        if s in self._usernames or s == self.__key:
            return self._token(s)
        out = _API_PATH.sub(lambda m: f"/api/{self._tok_seg(m.group(1))}/", s)
        for u in sorted(self._usernames | {self.__key}, key=len, reverse=True):
            if u and u in out:
                out = out.replace(u, self._token(u))
        return out

    def _tok_seg(self, seg: str) -> str:
        return seg if seg.startswith("key:") else self._token(seg)

    def _tok(self, obj: Any, *, owner: bool = False) -> Any:
        if isinstance(obj, str):
            if owner and obj and not obj.startswith("key:"):
                return self._token(obj)  # an owner whose key left the whitelist
            return self._tok_str(obj)
        if isinstance(obj, list):
            return [self._tok(x) for x in obj]
        if isinstance(obj, dict):
            return {self._tok_str(k) if isinstance(k, str) else k: self._tok(v, owner=(k == "owner"))
                    for k, v in obj.items()}
        return obj

    def generation(self, raw: str) -> str:
        """`key:<label>@<hmac8>`: our web key is `web`, a configured hmac8 its label, else the
        hmac8 itself. Used for a schedule's `command.address` only."""
        h = self._hmac8(raw)
        return generation_token(OUR_LABEL if raw == self.__key else self._labels.get(h, h), h)

    def _gen_command(self, cmd: Any) -> None:
        if isinstance(cmd, dict) and isinstance(cmd.get("address"), str):
            parts = cmd["address"].split("/", 3)
            if len(parts) == 4 and parts[0] == "" and parts[1] == "api" and parts[2] and \
                    not parts[2].startswith("key:"):
                cmd["address"] = f"/api/{self.generation(parts[2])}/{parts[3]}"

    def schedule_generations(self, obj: Any, path: str) -> Any:
        """The one place a username becomes a generation token: every schedule's `command.address` in a
        read of `/` (full), `/schedules`, `/schedules/N`, and a `/schedules/N/command` success echo."""
        obj = json.loads(json.dumps(obj))
        if path == "" and isinstance(obj, dict):
            for sch in (obj.get("schedules") or {}).values():
                if isinstance(sch, dict):
                    self._gen_command(sch.get("command"))
        elif path == "/schedules" and isinstance(obj, dict):
            for sch in obj.values():
                if isinstance(sch, dict):
                    self._gen_command(sch.get("command"))
        elif _SCHED_ONE.match(path) and isinstance(obj, dict):
            self._gen_command(obj.get("command"))
        elif (path == "/schedules" or _SCHED_ONE.match(path)) and isinstance(obj, list):
            for x in obj:
                ok = x.get("success") if isinstance(x, dict) else None
                if isinstance(ok, dict):
                    for k, v in ok.items():
                        if _SCHED_FIELD.match(str(k)):
                            self._gen_command(v)
        return obj

    def tokenise(self, obj: Any) -> Any:
        """Tokenise a decoded body, then sweep for anything key-shaped that survived."""
        out = self._tok(obj)
        blob = json.dumps(out)
        if KEY_SHAPE.search(blob):
            self._alert("tokeniser_miss", self.bridge_id, "key-shaped string past the client boundary; redacted")
            out = json.loads(KEY_SHAPE.sub(lambda m: "key:miss-" + token_for(m.group(0), self._salt)[4:], blob))
        return out

    # ------------------------------------------------------------------ GET only
    def _get(self, path: str) -> Any:
        try:
            resp = self._http.get(f"{self._base}/api/{self.__key}{path}",
                                  extensions={"sni_hostname": self.bridge_id.lower()})
        except httpx.ConnectError as e:
            if isinstance(e.__context__, ssl.SSLError) or "CERTIFICATE" in str(e).upper():
                self._alert("tls_mismatch", self.bridge_id, "certificate refused")
                raise PinError(f"{self.bridge_id}: TLS verification failed") from None
            raise _read_error(self.bridge_id, "v1 GET", read_failure(e)) from None
        except httpx.HTTPError as e:
            raise _read_error(self.bridge_id, "v1 GET", read_failure(e)) from None
        try:
            check_peer(resp, self.bridge_id)
        except PinError:
            self._alert("tls_mismatch", self.bridge_id, "leaf CN is not the bridge id")
            raise
        if resp.status_code != 200:
            raise _read_error(self.bridge_id, "v1 GET", f"HTTP {resp.status_code}")
        try:
            body = resp.json()
        except ValueError:
            raise _read_error(self.bridge_id, "v1 GET", "invalid_json") from None
        if isinstance(body, list) and body and isinstance(body[0], dict) and "error" in body[0]:
            raise BridgeError(f"{self.bridge_id}: {json.dumps(self.tokenise(body))}")
        return body

    def refresh_whitelist(self) -> Mapping[str, Any]:
        """Fetch `/config`, learn every whitelist username, return the tokenised config."""
        raw = self._get("/config")
        wl = raw.get("whitelist", {}) if isinstance(raw, dict) else {}
        self._usernames = frozenset(k for k in wl if isinstance(k, str))
        self.whitelist_generations = frozenset(self._hmac8(k) for k in self._usernames)
        cfg: Mapping[str, Any] = self.tokenise(raw)
        return cfg

    def full(self) -> dict[str, Any]:
        """`GET /api/<key>` (every v1 class + config), tokenised."""
        body = self._get("")
        if isinstance(body, dict):
            wl = body.get("config", {}).get("whitelist", {})
            self._usernames = self._usernames | frozenset(k for k in wl if isinstance(k, str))
        out: dict[str, Any] = self.tokenise(self.schedule_generations(body, ""))
        return out

    def get_class(self, cls: str) -> dict[str, Any]:
        out: dict[str, Any] = self.tokenise(self.schedule_generations(self._get(f"/{cls}"), f"/{cls}"))
        return out

    def capabilities(self) -> dict[str, Any]:
        out: dict[str, Any] = self.tokenise(self._get("/capabilities"))
        return out

    def application_id(self, raw: str | None = None) -> str:
        """`GET /auth/v1` -> a key's `hue-application-id` (what `active_streamer.rid` names); this client's own
        key unless `raw` is given."""
        try:
            resp = self._http.get(f"{self._base}/auth/v1", headers={"hue-application-key": raw or self.__key},
                                  extensions={"sni_hostname": self.bridge_id.lower()})
        except httpx.HTTPError as e:
            raise BridgeError(f"{self.bridge_id}: {type(e).__name__} on GET /auth/v1") from None
        check_peer(resp, self.bridge_id)
        if resp.status_code in (401, 403):
            raise KeyRevoked(f"{self.bridge_id}: GET /auth/v1: HTTP {resp.status_code}")
        app = resp.headers.get("hue-application-id")
        if resp.status_code != 200 or not app:
            raise BridgeError(f"{self.bridge_id}: GET /auth/v1: HTTP {resp.status_code}")
        return str(app)

    def learn_aliases(self, raws: Sequence[str]) -> None:
        """Learn the stored username of each raw key (`application_id(raw)`), so a whitelist entry or a schedule
        command that names it reads back as that key's generation. Keeps only app id -> hmac8, never the key.
        A key the bridge no longer knows (`/auth/v1` refuses it: revoked, e.g. the rekey's retired generation)
        gets no alias and is skipped: its absence is what `--verify-removed` reads back.
        Only `KeyRevoked` (401/403) means revoked; any other failure (timeout, reset, 429, 5xx) is retried twice
        with backoff and then propagates, so a hiccup never reads as a removed key."""
        for raw in raws:
            if not raw:
                continue
            for attempt in range(3):
                try:
                    app = self.application_id(raw)
                    break
                except KeyRevoked:
                    app = ""
                    break
                except PinError:
                    raise
                except BridgeError:
                    if attempt == 2:
                        raise
                    time.sleep(0.5 * 2 ** attempt)
            if app:
                self._aliases[app] = hmac8(raw, self._salt)
        if self._aliases:
            self.refresh_whitelist()

    def get_v2(self, rtype: str, rid: str | None = None) -> list[dict[str, Any]]:
        """`GET /clip/v2/resource/<rtype>[/<rid>]` (the v2 key travels in the header), tokenised `data`.
        Read-only, like every method here; v2 writes live in `hue_bridge_ui.writer.v2`."""
        if not rtype.replace("_", "").isalpha() or (rid is not None and not _V2_RID.match(rid)):
            raise BridgeError(f"{self.bridge_id}: bad v2 resource address")
        tail = rtype if rid is None else f"{rtype}/{rid}"
        try:
            resp = self._http.get(f"{self._base}/clip/v2/resource/{tail}", headers={"hue-application-key": self.__key},
                                  extensions={"sni_hostname": self.bridge_id.lower()})
        except httpx.HTTPError as e:
            raise _read_error(self.bridge_id, f"v2 GET {rtype}", read_failure(e)) from None
        try:
            check_peer(resp, self.bridge_id)
        except PinError:
            self._alert("tls_mismatch", self.bridge_id, "leaf CN is not the bridge id")
            raise
        if resp.status_code != 200:
            raise _read_error(self.bridge_id, f"v2 GET {rtype}", f"HTTP {resp.status_code}")
        try:
            body = self.tokenise(resp.json())
        except ValueError:
            raise _read_error(self.bridge_id, f"v2 GET {rtype}", "invalid_json") from None
        data = body.get("data") if isinstance(body, dict) else None
        if not isinstance(data, list) or (isinstance(body, dict) and body.get("errors")):
            errors = body.get("errors", []) if isinstance(body, dict) else []
            codes = [e["type"] for e in errors if isinstance(e, dict) and type(e.get("type")) is int] if isinstance(errors, list) else []
            raise _read_error(self.bridge_id, f"v2 GET {rtype}",
                              f"invalid_envelope codes={codes}")
        return [d for d in data if isinstance(d, dict)]

    @contextmanager
    def eventstream(self, read_timeout: float | None = 90.0,
                    first_line_timeout: float | None = None) -> Iterator[Iterator[str]]:
        """`GET /eventstream/clip/v2`; yields an iterator of tokenised text lines.

        The socket carries TCP keepalive (`KEEPALIVE_SOCKET_OPTIONS`). `first_line_timeout`: no line within that
        many seconds of the request (headers included) shuts the connection down and raises `httpx.ReadTimeout`;
        after the first line only `read_timeout` applies.
        """
        timeout = httpx.Timeout(10.0, read=read_timeout)
        dog = _FirstLineWatchdog(first_line_timeout)
        try:
            with self._stream_http.stream(
                "GET", f"{self._base}/eventstream/clip/v2",
                headers={"hue-application-key": self.__key, "Accept": "text/event-stream"},
                timeout=timeout, extensions={"sni_hostname": self.bridge_id.lower(), "trace": dog.trace},
            ) as resp:
                try:
                    check_peer(resp, self.bridge_id)
                except PinError:
                    self._alert("tls_mismatch", self.bridge_id, "leaf CN is not the bridge id")
                    raise
                if resp.status_code != 200:
                    raise BridgeError(f"{self.bridge_id}: eventstream HTTP {resp.status_code}")
                yield (self._tok_str(line) for line in dog.lines(resp.iter_lines()))
        except httpx.ConnectError as e:
            if dog.fired:
                raise dog.timeout() from None
            if isinstance(e.__context__, ssl.SSLError) or "CERTIFICATE" in str(e).upper():
                self._alert("tls_mismatch", self.bridge_id, "certificate refused")
                raise PinError(f"{self.bridge_id}: TLS verification failed") from None
            raise BridgeError(f"{self.bridge_id}: unreachable") from None
        except (httpx.HTTPError, OSError):
            if dog.fired:
                raise dog.timeout() from None
            raise
        finally:
            dog.cancel()


class _FirstLineWatchdog:
    """Shuts the eventstream socket down when no line arrives within `after` s of the request.

    The socket comes from httpcore's `trace` extension (connect_tcp / start_tls `.complete`), so the watchdog
    covers the header wait as well as the first body line. Without `after` it does nothing.
    """

    def __init__(self, after: float | None) -> None:
        self.after = after
        self.fired = False
        self._done = False
        self._sock: socket.socket | None = None
        self._lock = threading.Lock()
        self._timer: threading.Timer | None = None
        if after is not None:
            self._timer = threading.Timer(after, self._fire)
            self._timer.daemon = True
            self._timer.start()

    def trace(self, name: str, info: dict[str, Any]) -> None:
        if name.endswith((".connect_tcp.complete", ".start_tls.complete")):
            stream = info.get("return_value")
            sock = stream.get_extra_info("socket") if stream is not None else None
            if isinstance(sock, socket.socket):
                with self._lock:
                    self._sock = sock
                    late = self.fired
                if late:
                    self._shutdown(sock)

    def _fire(self) -> None:
        with self._lock:
            if self._done:
                return
            self.fired = True
            sock = self._sock
        if sock is not None:
            self._shutdown(sock)

    @staticmethod
    def _shutdown(sock: socket.socket) -> None:
        try:  # the plain-socket shutdown: SSLSocket.shutdown would also drop its SSL object under the reader
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        except OSError:
            pass

    def lines(self, it: Iterator[str]) -> Iterator[str]:
        try:
            for line in it:
                with self._lock:
                    self._done = True
                    fired = self.fired
                if fired:
                    raise self.timeout()
                yield line
        except (httpx.HTTPError, OSError):
            if self.fired:  # the read the shutdown broke
                raise self.timeout() from None
            raise
        if self.fired:  # the shutdown read as a clean end of a `Connection: close` body
            raise self.timeout()

    def timeout(self) -> httpx.ReadTimeout:
        return httpx.ReadTimeout(f"no eventstream line within {self.after}s")

    def cancel(self) -> None:
        with self._lock:
            self._done = True
        if self._timer is not None:
            self._timer.cancel()
